"""Measure retention of newer evidence when older session passages were copied."""

import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


NAMESPACES = ('synthetic/codex', 'synthetic/claude', 'synthetic/hermes')
COPY_COUNTS = (2, 4, 8, 20, 50, 99, 100, 120, 160, 300, 480, 510)
BUDGETS = (220, 340, 600)


def benchmark(module):
    sys.path.insert(0, str(module))
    from session_memory import SessionMemory

    cases = []
    with TemporaryDirectory(prefix='miller-federated-') as directory:
        store = SessionMemory(Path(directory) / 'sessions.sqlite')
        for index, count in enumerate(COPY_COUNTS):
            marker = f'BOXCHANGE{index:02}'
            old = f'{marker} 北库入库采用单人签字。'
            new = f'{marker} 更正，北库入库改两人复核。一次性授权和审计日志仍按规定执行。'
            day = date(2026, 9, 1) + timedelta(days=index)
            rows = [{'namespace': NAMESPACES[i % 3], 'session_id': f'{index:02}-s{i:03}', 'turn_id': 'm',
                     'ordinal': 1, 'observed_at': day.isoformat() + 'T08:00:00Z', 'speaker': 'user', 'content': old}
                    for i in range(count)]
            target = {**rows[0], 'session_id': f'{index:02}-latest', 'content': new,
                      'observed_at': (day + timedelta(days=1)).isoformat() + 'T08:00:00Z'}
            store.ingest([*rows, target])
            for budget in BUDGETS:
                result = store.context(NAMESPACES, marker, budget_chars=budget)
                retained = {ref['session_id'] for ref in result['references']}
                candidates = {ref['session_id'] for ref in result['candidate_ids']}
                cases.append({'copies': count, 'budget_chars': budget, 'retained_copies': result['context'].count(old),
                              'correction_candidate': target['session_id'] in candidates,
                              'correction_retained': target['session_id'] in retained,
                              'scan_capped': result.get('candidate_scan_capped', False),
                              'returned_chars': result['returned_chars'], 'context': result['context']})
    summary = []
    for budget in BUDGETS:
        rows = [row for row in cases if row['budget_chars'] == budget]
        summary.append({'budget_chars': budget, 'cases': len(rows),
                        'corrections_retained': sum(row['correction_retained'] for row in rows),
                        'duplicates_rendered': sum(max(0, row['retained_copies'] - 1) for row in rows),
                        'scan_capped': sum(row['scan_capped'] for row in rows)})
    return {'summary': summary, 'cases': cases}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--module', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = benchmark(args.module.resolve())
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps(report['summary']))
