"""Exercise source-bound retry, queue reconciliation and interrupted readback."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import sys

from memory_batch_retry import apply_retry, preview_retry
from memory_review_queue import _connect, list_queue, refresh_queue


def smoke(engine):
    sys.path.insert(0, str(engine / 'memory-hub'))
    from memory_hub import MemoryHub

    with TemporaryDirectory(prefix='memory-retry-') as directory:
        root = Path(directory)
        vault = root / 'vault'
        inbox = vault / 'work'
        inbox.mkdir(parents=True)
        source = inbox / '待重试.md'
        text = '恢复演练验证了当天的备份。'
        source.write_text(text, encoding='utf-8')
        unrelated = inbox / '其他批次.md'
        unrelated.write_text('另一份记录保持待处理。', encoding='utf-8')
        config = root / 'config.json'
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(root),
            'inputs': [{'kind': 'work', 'path': 'work', 'project': '重试测试'}]}), encoding='utf-8')
        hub = MemoryHub(config, track_references=False)
        hub.scan()
        with hub.read_connect() as db:
            target = db.execute('SELECT id FROM sources WHERE path=?', (str(source),)).fetchone()[0]
        daily = root / 'memory/daily_status.json'
        daily.parent.mkdir()

        def failed(at):
            daily.write_text(json.dumps({'status': 'error', 'finished_at': at,
                'phases': {'knowledge': {'status': 'partial', 'analysis': {'pending_units': 2, 'errors': [
                    {'stage': 'extract', 'error_type': 'TimeoutError', 'source_id': target}]}}}}), encoding='utf-8')

        failed('2026-11-25T00:02:00+08:00')
        refresh_queue(hub)
        case = list_queue(hub)['findings'][0]['id']
        view = preview_retry(hub, case, show_passages=True)
        evidence = next(p['id'] for p in view['passages'] if p['text'] == text)
        plan = {'binding': view['binding'], 'plan': {'entities': [], 'records': [
            {'kind': 'event', 'entities': [], 'evidence_ids': [evidence], 'claim_type': 'reported'}]}}
        stale = {**plan, 'binding': {**plan['binding'], 'revision': 99}}
        try:
            apply_retry(hub, case, stale)
        except ValueError:
            pass
        else:
            raise AssertionError('Stale plan was accepted')
        assert hub.status()['records'] == 0 and hub.status()['pending_units'] == 2

        path = root / 'plan.json'
        path.write_text(json.dumps(plan), encoding='utf-8')
        cmd = [sys.executable, str(Path(__file__).with_name('memoryctl.py')), '--config', str(config),
               '--engine', str(engine), 'rumination-retry', str(case), '--plan-file', str(path)]
        result = json.loads(subprocess.check_output(cmd, encoding='utf-8'))
        assert result['status'] == 'verified' and result['records_verified'] == 1
        assert result['units_processed'] == 1 and not result['reused_commit'] and not result['model_calls']
        assert hub.status()['pending_units'] == 1
        with _connect(hub, write=True) as db, db:
            db.execute('UPDATE batch_retries SET completed_at=NULL')
        reused = json.loads(subprocess.check_output(cmd, encoding='utf-8'))
        assert reused['reused_commit'] and hub.status()['records'] == 1
        assert refresh_queue(hub)['queue']['maintenance']['not_seen'] == 1
        assert list_queue(hub, case=case)['finding']['state'] == 'not_seen'
        assert json.loads(daily.read_text())['status'] == 'error'

        failed('2026-11-26T00:02:00+08:00')
        assert refresh_queue(hub)['queue']['maintenance']['reopened'] == 1
        assert list_queue(hub, case=case)['finding']['state'] == 'open'
    print('PASS: scoped local retry, stale plan rejection, evidence and commit readback, '
          'receipt recovery, unrelated pending data and newer failure')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    smoke(parser.parse_args().engine.resolve())
