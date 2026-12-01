"""Verify review continuity and recovery with a real local Memory Hub."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from memory_review_queue import list_queue, record_note, refresh_queue


def smoke(engine):
    sys.path.insert(0, str(engine / 'memory-hub'))
    from memory_hub import MemoryHub

    with TemporaryDirectory(prefix='memory-review-queue-') as temp:
        root = Path(temp)
        home = root / 'home'
        vault = root / 'vault'
        config = home / 'memory-hub/config.json'
        config.parent.mkdir(parents=True)
        source = vault / 'work/2026-11-25.md'
        source.parent.mkdir(parents=True)
        statement = '合成项目每周检查抽屉清单。'
        source.write_text(statement, encoding='utf-8')
        stat = source.stat()
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(home),
                                      'inputs': [{'path': 'work', 'kind': 'work', 'project': '示例'}]},
                                     ensure_ascii=False), encoding='utf-8')
        hub = MemoryHub(config, track_references=False)
        hub.scan()
        result = hub.analyze(1, lambda batch: {'entities': [], 'records': [{
            'kind': 'decision', 'title': '检查抽屉清单', 'statement': statement,
            'claim_type': 'reported', 'entities': [], 'occurred_at': None,
            'evidence': [{'unit_id': batch['units'][0]['id'], 'quote': statement}]}]})
        assert result['records'] == 1 and not result['errors'], result
        with hub.connect() as db:
            record = dict(db.execute('SELECT * FROM records').fetchone())
            parent = record['id']
            payload = {**json.loads(record['payload']), 'based_on': [parent]}
            record.update(id='workflow-example', source_id=None, kind='workflow', status='confirmed',
                          payload=json.dumps(payload, ensure_ascii=False))
            fields = list(record.keys())
            db.execute(f"INSERT INTO records({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",
                       [record[key] for key in fields])
        receipt = home / 'memory/daily_status.json'
        receipt.parent.mkdir()

        def daily(knowledge_status):
            errors = [{'stage': 'extract', 'error_type': 'TimeoutError', 'source_id': 'example-source'}]
            receipt.write_text(json.dumps({'status': 'error' if knowledge_status == 'partial' else 'ok',
                'finished_at': datetime.now(timezone.utc).isoformat(),
                'phases': {'knowledge': {'status': knowledge_status, 'analysis': {
                    'errors': errors if knowledge_status == 'partial' else [],
                    'pending_units': 1 if knowledge_status == 'partial' else 0}}}}),
                encoding='utf-8')

        assert not list_queue(hub)['findings']
        daily('partial')
        db_before = hub.database.read_bytes()
        first = refresh_queue(hub, limit=1)['queue']
        assert first['records']['new'] == 1 and first['maintenance']['new'] == 1
        assert not first['maintenance']['complete']
        cases = {r['lane']: r for r in list_queue(hub)['findings']}
        workflow_id, maintenance_id = cases['records']['id'], cases['maintenance']['id']
        assert cases['records']['detail']['parents'][0]['record_id'] == parent
        assert cases['maintenance']['detail']['next_action'] == 'check_extractor_timeout'
        review = '先核对完整流程依据。'
        assert not record_note(hub, workflow_id, review)['unchanged']
        assert record_note(hub, workflow_id, review)['unchanged']
        second = refresh_queue(hub, limit=1)['queue']
        assert second['records']['still_open'] == 1 and second['maintenance']['still_open'] == 1
        assert second['records']['new'] == second['maintenance']['new'] == 0
        assert hub.database.read_bytes() == db_before

        hub.confirm(parent, 'Explicit synthetic test confirmation')
        source.unlink()
        receipt.write_text('{', encoding='utf-8')
        partial = refresh_queue(hub)['queue']
        assert not partial['records']['complete'] and not partial['maintenance']['complete']
        assert list_queue(hub, case=workflow_id)['finding']['state'] == 'open'
        assert list_queue(hub, case=maintenance_id)['finding']['state'] == 'open'

        source.write_text(statement, encoding='utf-8')
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        daily('ok')
        finished = refresh_queue(hub)['queue']
        assert finished['records']['complete'] and finished['maintenance']['complete']
        assert finished['open'] == 0
        actual = list_queue(hub, case=workflow_id)
        assert actual['finding']['state'] == 'not_seen' and actual['notes'][0]['note'] == review

        daily('partial')
        resumed = refresh_queue(hub)['queue']
        assert resumed['maintenance']['reopened'] == 1
        assert list_queue(hub)['findings'][0]['id'] == maintenance_id

        ctl = [sys.executable, str(Path(__file__).with_name('memoryctl.py')), '--engine', str(engine)]
        backup, restored = root / 'backup', root / 'restored'
        subprocess.check_output([*ctl, '--config', str(config), 'backup', str(backup), '--with-review-queue'],
                                encoding='utf-8')
        receipt_json = subprocess.check_output([*ctl, 'restore', str(backup), str(restored)], encoding='utf-8')
        assert json.loads(receipt_json)['status'] == 'ok', receipt_json
        found = subprocess.check_output([*ctl, '--config', str(restored / 'memory-hub/config.json'),
                                        'rumination-queue', '--case', str(workflow_id)], encoding='utf-8')
        assert json.loads(found)['notes'][0]['note'] == review
        assert json.loads(found)['finding']['state'] == 'not_seen'
    print('PASS: actual audit input, stable case IDs, incomplete-scan protection, note dedupe, '
          'reopening and queue backup/restore')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    smoke(parser.parse_args().engine.resolve())
