"""Verify dated recall across a confirmed correction using the real stdio MCP."""

import argparse
import asyncio
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from memory_mcp import add_engine_path
from smoke_test import call, connect


PROJECT = '时间线合成项目'
BOUNDARY = '2026-10-01'


def evaluation_case(name, question, packet, answer, evidence_id=None):
    records = [{'id': row['id'], 'statement': row['statement'], 'validity': row['validity'],
                'quotes': [proof['quote'] for proof in row['evidence']]}
               for row in packet['categories']['decision']]
    return {'id': name, 'question': question, 'packet': {'records': records, 'status': packet['meta']['temporal_result']},
            'expected': {'answer': answer, 'evidence_id': evidence_id}}


async def run(engine, baseline=None):
    add_engine_path(engine)
    from memory_hub import MemoryHub, ZONE
    from memory_freshness import FreshnessChecker
    from memory_snapshot import export_snapshot, load_snapshot, snapshot_bytes
    from structured_memory import StructuredRecallHub, recall_packet

    class FullCandidatePage:
        def query(self, *args, **kwargs):
            return [{'status': 'source'}] * kwargs['limit']

    capped = StructuredRecallHub(FullCandidatePage(), confirmed_only=True)
    assert capped.query('test') == [] and capped.incomplete_confirmed_search

    with TemporaryDirectory(prefix='memory-timeline-') as directory:
        root = Path(directory)
        vault = root / 'vault'
        source_dir = vault / 'project'
        source_dir.mkdir(parents=True)
        other_dir = vault / 'other'
        other_dir.mkdir()
        notes = {
            'old': ('旧版验收规则采用单签。', '2026-06-01'),
            'new': ('新版验收规则采用双签。', '2026-10-01'),
            'other': ('另一项目验收规则采用四签。', '2026-10-01'),
            'stale': ('过期来源声称验收规则无需签字。', '2026-10-01'),
            'candidate': ('待审核验收规则拟采用附签。', '2026-10-01'),
            'legacy-old': ('包装规则使用蓝纸。', '2026-06-01'),
            'legacy-new': ('包装规则使用红纸。', '2026-10-01'),
            'conflict-a': ('仓库规则使用软锁。', '2026-09-01'),
            'conflict-b': ('仓库规则使用硬锁。', '2026-09-01'),
            'future-old': ('门禁方案使用感应卡。', '2026-06-01'),
            'future-new': ('门禁方案改用指纹。', '2026-10-01'),
            'expired': ('临时验收办法使用黄色盖章。', '2026-09-01'),
            'expired-next': ('临时验收办法改为绿色盖章。', '2026-10-01'),
            'workflow': ('门禁巡检按凭据查验、记录结果。', '2026-10-01'),
        }
        paths = {}
        for name, (statement, observed) in notes.items():
            path = (other_dir if name == 'other' else source_dir) / f'{name}_{observed}.md'
            path.write_text(statement, encoding='utf-8')
            paths[name] = path
        config = root / 'config.json'
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(root),
            'inputs': [{'kind': 'work', 'path': 'project', 'project': PROJECT},
                       {'kind': 'work', 'path': 'other', 'project': '另一合成项目'}]}, ensure_ascii=False), encoding='utf-8')
        hub = MemoryHub(config, track_references=False)
        hub.scan()

        def extract(batch):
            name = Path(batch['source']['path']).stem.split('_')[0]
            statement, _ = notes[name]
            unit = next(u for u in batch['units'] if statement in u['content'])
            title = '仓库规则' if name.startswith('conflict-') else name
            return {'entities': [], 'records': [{'kind': 'decision', 'title': title, 'statement': statement,
                'claim_type': 'reported', 'entities': [], 'occurred_at': None,
                'evidence': [{'unit_id': unit['id'], 'quote': statement}]}]}

        result = hub.analyze(max_batches=len(notes), extractor=extract)
        assert result['records'] == len(notes) and not result['errors'], result
        with hub.read_connect() as db:
            ids = {Path(r['path']).stem.split('_')[0]: r['id'] for r in db.execute(
                'SELECT r.id,s.path FROM records r JOIN sources s ON s.id=r.source_id')}
        for key in ids.keys() - {'candidate'}:
            hub.confirm(ids[key], 'Synthetic fixture confirmation')
        hub.supersede(ids['old'], ids['new'], 'Synthetic dated correction', effective_at='2026年10月1日')
        hub.supersede(ids['legacy-old'], ids['legacy-new'], 'Synthetic correction without date')
        today = datetime.now(ZONE).date()
        scheduled_day = (today + timedelta(days=1)).isoformat()
        hub.supersede(ids['future-old'], ids['future-new'], 'Synthetic future correction', effective_at=scheduled_day)
        with hub.connect() as db:
            previous = json.loads(db.execute('SELECT payload FROM records WHERE id=?', (ids['expired'],)).fetchone()[0])
            previous['valid_to'] = today.isoformat()
            db.execute('UPDATE records SET payload=? WHERE id=?', (json.dumps(previous), ids['expired']))
            procedure = json.loads(db.execute('SELECT payload FROM records WHERE id=?', (ids['workflow'],)).fetchone()[0])
            procedure['based_on'] = [ids['future-old']]
            db.execute("UPDATE records SET kind='workflow',payload=? WHERE id=?", (json.dumps(procedure), ids['workflow']))
        hub.supersede(ids['expired'], ids['expired-next'], 'Synthetic expiry and later replacement', effective_at=scheduled_day)
        hub.handoff(PROJECT, 'CURRENT_HANDOFF_SYNTHETIC')
        paths['stale'].write_text('Source changed after extraction.', encoding='utf-8')
        published = hub.publish()
        index = Path(published['index']).read_text(encoding='utf-8')
        assert ids['future-old'] in index and ids['future-new'] not in index
        assert ids['expired'] not in index and ids['expired-next'] not in index
        before = hub.database.read_bytes()
        if baseline is not None:
            previous = subprocess.check_output([sys.executable, str(baseline / 'memoryctl.py'),
                '--engine', str(baseline / 'engine'), '--config', str(config), 'hub', 'packet', '门禁方案',
                '--project', PROJECT, '--categories', 'decision'], encoding='utf-8', timeout=15)
            assert [row['id'] for row in json.loads(previous)['categories']['decision']] == [ids['future-new']]
        boundary = datetime.combine(date.fromisoformat(scheduled_day), time.min, ZONE)
        before_boundary = boundary - timedelta(microseconds=1)
        for instant, wanted in ((before_boundary, 'future-old'), (boundary, 'future-new')):
            packet = recall_packet(hub, '门禁方案', project=PROJECT, categories=['decision'],
                                   confirmed_only=True, freshness=FreshnessChecker(hub, validity_at=instant))
            rows = packet['categories']['decision']
            assert len(rows) == 1 and rows[0]['id'] == ids[wanted] and rows[0]['status'] == 'confirmed'
            exported, _ = export_snapshot(hub, PROJECT, [ids['future-old'], ids['future-new']], now=instant)
            assert [row['id'] for row in exported['records']] == [ids[wanted]]
            if wanted == 'future-old':
                snapshot = root / 'before.json'
                snapshot.write_bytes(snapshot_bytes(exported))
                assert load_snapshot(snapshot, boundary, PROJECT)[2] == []
                assert rows[0]['stored_status'] == 'superseded'
            workflow = recall_packet(hub, '门禁巡检', project=PROJECT, categories=['workflow'],
                                     freshness=FreshnessChecker(hub, validity_at=instant))
            assert bool(workflow['categories']['workflow']) == (wanted == 'future-old')
        empty = recall_packet(hub, '验收规则', project=PROJECT, effective_at=date(2026, 10, 1), categories=[])
        assert empty['categories'] == {} and empty['meta']['temporal_result'] == 'insufficient'
        evaluation = []
        async with connect(engine, config) as client:
            before_change = await call(client, 'recall', project=PROJECT, text='验收规则',
                                      categories=['decision'], effective_at='2026-09-30')
            assert before_change['scope']['effective_at'] == '2026-09-30'
            assert [r['id'] for r in before_change['categories']['decision']] == [ids['old']], before_change
            assert before_change['meta']['temporal_result'] == 'supported' and before_change['handoff'] is None
            assert before_change['categories']['decision'][0]['status'] == 'superseded'
            evaluation.append(evaluation_case('before', '9 月 30 日的验收需要什么签字？', before_change,
                                              '单签', ids['old']))
            after_change = await call(client, 'recall', project=PROJECT, text='验收规则',
                                     categories=['decision'], effective_at=BOUNDARY)
            assert after_change['scope']['effective_at'] == BOUNDARY
            assert [r['id'] for r in after_change['categories']['decision']] == [ids['new']], after_change
            assert all(r['id'] not in (ids['other'], ids['stale']) for r in after_change['categories']['decision'])
            assert after_change['categories']['decision'][0]['validity']['from'] == '2026年10月1日'
            evaluation.append(evaluation_case('after', '10 月 1 日的验收需要什么签字？', after_change,
                                              '双签', ids['new']))
            for topic, day in (('验收规则', '2026-02-01'), ('包装规则', '2026-11-01'), ('停电规则', BOUNDARY)):
                unknown = await call(client, 'recall', project=PROJECT, text=topic, categories=['decision'], effective_at=day)
                assert not unknown['categories']['decision'] and unknown['meta']['temporal_result'] == 'insufficient', unknown
                evaluation.append(evaluation_case(f'missing-{len(evaluation)}', f'{day} 的{topic}是什么？',
                                                  unknown, '证据不足'))
            conflicting = await call(client, 'recall', project=PROJECT, text='仓库规则',
                                     categories=['decision'], effective_at=BOUNDARY)
            assert not conflicting['categories']['decision'] and conflicting['meta']['temporal_result'] == 'conflicting', conflicting
            evaluation.append(evaluation_case('conflict', '10 月 1 日的仓库使用什么锁？', conflicting, '有冲突'))
            bad_date = await client.call_tool('recall', {'project': PROJECT, 'text': '验收规则', 'effective_at': 'not-a-date'})
            assert bad_date.is_error
            scheduled = await call(client, 'recall', project=PROJECT, text='门禁方案',
                                   categories=['decision'], effective_at=today.isoformat())
            assert [row['id'] for row in scheduled['categories']['decision']] == [ids['future-old']], scheduled
            future = await client.call_tool('recall', {'project': PROJECT, 'text': '门禁方案', 'effective_at': scheduled_day})
            assert future.is_error
            confirmed = await call(client, 'recall', project=PROJECT, text='验收规则',
                                   categories=['decision'], confirmed_only=True, search_mode='literal')
            assert confirmed['handoff'] is None and confirmed['meta']['confirmed_only']
            assert [row['id'] for row in confirmed['categories']['decision']] == [ids['new']], confirmed
            for only_confirmed in (False, True):
                current_gate = await call(client, 'recall', project=PROJECT, text='门禁方案', categories=['decision'],
                                          confirmed_only=only_confirmed, search_mode='literal')
                assert [row['id'] for row in current_gate['categories']['decision']] == [ids['future-old']]
                expired = await call(client, 'recall', project=PROJECT, text='临时验收办法', categories=['decision'],
                                      confirmed_only=only_confirmed, search_mode='literal')
                assert not expired['categories']['decision']
            paths['old'].write_text('The original historical evidence was revised.', encoding='utf-8')
            past_without_source = await call(client, 'recall', project=PROJECT, text='验收规则',
                                             categories=['decision'], effective_at='2026-09-30')
            assert past_without_source['meta']['temporal_result'] == 'insufficient'
            assert not past_without_source['categories']['decision']
        assert hub.database.read_bytes() == before
    print('PASS: current and dated recall, exact boundary, aged workflows, snapshot and Obsidian index')
    return evaluation


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', required=True, type=Path)
    parser.add_argument('--baseline', type=Path, help='verify premature activation against an extracted v0.23.0 package')
    parser.add_argument('--output', type=Path, help='write synthetic reader-evaluation cases to a new file')
    args = parser.parse_args()
    evaluation = asyncio.run(run(args.engine.resolve(), args.baseline.resolve() if args.baseline else None))
    if args.output:
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(evaluation, stream, ensure_ascii=False, indent=2)
