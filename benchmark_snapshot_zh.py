"""Replay the public-guide Chinese recall fixture through a packaged snapshot MCP."""

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from benchmark_zh_recall import FACTS, NATURAL_QUESTIONS, QUESTIONS


async def measure_groups(module, facts, groups):
    records = [dict(id=f'fact-{number}', title=title, kind='decision', statement=fact,
                    status='confirmed', occurred_at=None, observed_at=None, valid_to=None)
               for number, (title, fact) in enumerate(facts.items())]
    stamp = datetime.now(timezone.utc)
    outcomes = {}
    with TemporaryDirectory(prefix='miller-snapshot-zh-') as directory:
        snapshot = Path(directory) / 'snapshot.json'
        snapshot.write_text(json.dumps(dict(version=1, project='Synthetic', records=records,
                                           exported_at=stamp.isoformat(),
                                           expires_at=(stamp + timedelta(hours=1)).isoformat()),
                                       ensure_ascii=False), encoding='utf-8')
        command = ['-I', '-B', str(module / 'memory_snapshot.py'), str(snapshot), '--project', 'Synthetic']
        launch = StdioServerParameters(command=sys.executable, args=command)
        async with stdio_client(launch) as (reader, writer):
            async with ClientSession(reader, writer, read_timeout_seconds=20) as client:
                await client.initialize()
                for group, cases in groups.items():
                    outcomes[group] = []
                    for answer, query in cases:
                        result = await client.call_tool('recall', {'text': query})
                        assert not result.is_error, result
                        data = result.structured_content
                        direct = [row['title'] for row in data['records']]
                        related = data.get('related_topics', [])
                        if related:
                            assert not direct and all(set(row) == {'id', 'title'} for row in related)
                        outcomes[group].append({'query': query, 'expected': answer, 'direct': direct,
                                                'titles': direct + [row['title'] for row in related]})
    return outcomes


async def measure(module):
    guide = (module / 'README-module.md').read_text(encoding='utf-8')
    assert all(fact in guide for fact in FACTS.values())
    holdout_path = Path(__file__).with_name('tests') / 'fixtures/snapshot_zh_holdout.json'
    holdout = json.loads(holdout_path.read_text(encoding='utf-8'))
    outcomes = await measure_groups(module, FACTS, {
        'short': [(title, title) for title in FACTS],
        'framed': [(title, query) for title, query, _ in QUESTIONS],
        'natural': [(title, query) for title, query, _ in NATURAL_QUESTIONS],
    })
    outcomes.update(await measure_groups(module, holdout['facts'], {'holdout': holdout['cases']}))
    totals = {}
    for group, results in outcomes.items():
        positives = [row for row in results if row['expected'] is not None]
        negatives = [row for row in results if row['expected'] is None]
        totals[group] = {'positive': len(positives), 'negative': len(negatives),
                         'top1': sum(row['titles'][:1] == [row['expected']] for row in positives),
                         'top5': sum(row['expected'] in row['titles'] for row in positives),
                         'direct_top1': sum(row['direct'][:1] == [row['expected']] for row in positives),
                         'no_statement': sum(not row['direct'] for row in negatives)}
    return {'totals': totals, 'cases': outcomes}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--module', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = asyncio.run(measure(args.module.resolve()))
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
    print(json.dumps(report['totals']))
