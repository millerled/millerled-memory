"""Check benchmark regression detection and incompatible-run rejection."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def smoke(engine):
    runner = Path(__file__).with_name('memory_bench.py')
    with tempfile.TemporaryDirectory(prefix='memory-bench-test-') as temporary:
        root = Path(temporary)
        data = [{'sample_id': 'synthetic', 'conversation': {
            'session_1': [{'speaker': 'user', 'dia_id': f'D1:{i}', 'text': 'unrelated filler ' * 5}
                          for i in range(1, 11)],
            'session_2': [{'speaker': 'user', 'dia_id': 'D2:1',
                           'text': 'The verification code is code_z9. ' + 'context ' * 6}],
        }, 'qa': [{'question': 'code_z9', 'answer': 'unused by retrieval',
                    'evidence': ['D2:1'], 'category': 1}]}]
        source = root / 'fixture.json'
        source.write_text(json.dumps(data), encoding='utf-8')
        output = root / 'run'
        subprocess.run([sys.executable, str(runner), 'run', '--dataset', 'locomo', '--data', str(source),
                        '--engine', str(engine), '--output', str(output), '--strategies', 'bm25', 'head',
                        '--budgets', '200'], capture_output=True, check=True, timeout=20)
        comparison = root / 'compare'
        subprocess.run([sys.executable, str(runner), 'compare', '--before', str(output), '--after', str(output),
                        '--baseline', 'bm25', '--candidate', 'head', '--output', str(comparison)],
                       capture_output=True, check=True, timeout=20)
        result = json.loads((comparison / 'comparison.json').read_text(encoding='utf-8'))
        assert result['summary'][0]['regressed'] == 1
        rows = [json.loads(line) for line in (comparison / 'changed-cases.jsonl').read_text().splitlines()]
        assert rows[0]['lost_ids'] == ['D2:1'] and rows[0]['after_stage'] == 'context_budget'
        other = root / 'different'
        shutil.copytree(output, other)
        manifest = json.loads((other / 'manifest.json').read_text())
        manifest['dataset_sha256'] = 'different'
        (other / 'manifest.json').write_text(json.dumps(manifest))
        rejected = subprocess.run([sys.executable, str(runner), 'compare', '--before', str(output),
                                   '--after', str(other), '--baseline', 'bm25', '--candidate', 'bm25',
                                   '--output', str(root / 'rejected')], capture_output=True, timeout=20)
        assert rejected.returncode != 0 and not (root / 'rejected').exists()
    print('PASS: known evidence recall, deliberate regression detection, lost evidence attribution, '
          'budget classification, and incompatible dataset rejection')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    smoke(parser.parse_args().engine.resolve())
