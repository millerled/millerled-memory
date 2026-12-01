"""Resume one failed extraction batch from a local, evidence-bound plan."""

import json

from memory_review_queue import SCHEMA, _connect, _dump, _issue_key, _now, list_queue

RECORD_FIELDS = {'kind', 'title', 'summary', 'entities', 'evidence_ids', 'occurred_at',
                 'event_status', 'planned_at', 'relation_type', 'claim_type'}


def _case(hub, case):
    item = list_queue(hub, case=case)['finding']['detail']
    if (item['kind'] != 'maintenance_failure' or item.get('stage') != 'extract'
            or not item.get('source_id') or not item.get('receipt_finished_at')):
        raise ValueError('Case does not identify a failed source extraction')
    return item


def _source(hub, db, source_id):
    from memory_freshness import FreshnessChecker

    row = db.execute('SELECT * FROM sources WHERE id=? AND present=1', (source_id,)).fetchone()
    if row is None or not FreshnessChecker(hub).verify_source(db, source_id, row['revision'])['current']:
        raise ValueError('Source revision is unavailable or has changed. Rescan before retry')
    return dict(row)


def _pending(hub, item):
    with hub.read_connect() as db:
        db.execute('BEGIN')
        source = _source(hub, db, item['source_id'])
        units = [dict(row) for row in db.execute(
            'SELECT * FROM units WHERE source_id=? AND revision=? AND processed=0 ORDER BY ordinal,id',
            (source['id'], source['revision']))]
    if not units:
        raise ValueError('No pending units for this source')
    if sum(len(row['content']) for row in units) > min(18000, hub.config.get('batch_chars', 18000)):
        raise ValueError('Source exceeds the single-batch limit')
    return {'source': source, 'units': units}


def _binding(case, item, batch):
    return {'case': case, 'failure_at': item['receipt_finished_at'], 'source_id': item['source_id'],
            'revision': batch['source']['revision'], 'unit_ids': [u['id'] for u in batch['units']]}


def preview_retry(hub, case, *, show_passages=False):
    item = _case(hub, case)
    batch = _pending(hub, item)
    result = {'binding': _binding(case, item, batch), 'status': 'pending',
              'units': len(batch['units']), 'model_calls': 0}
    if show_passages:
        result['passages'] = hub.passages(batch)
    return result


def _verified(hub, binding):
    """Check committed plan, source revision, processed units and current records."""
    from memory_freshness import FreshnessChecker
    from memory_hub import uid

    with hub.read_connect() as db:
        db.execute('BEGIN')
        source = _source(hub, db, binding['source_id'])
        if source['revision'] != binding['revision']:
            return None
        plan = db.execute('SELECT * FROM plans WHERE id=? AND source_id=? AND revision=?',
                          (binding['plan_id'], source['id'], source['revision'])).fetchone()
        if not plan or plan['applied'] != 1 or json.loads(plan['unit_ids']) != binding['unit_ids']:
            return None
        units = {row['id']: row['processed'] for row in db.execute(
            'SELECT id,processed FROM units WHERE source_id=? AND revision=?',
            (source['id'], source['revision']))}
        if (not binding['unit_ids'] or any(units.get(i) != 1 for i in binding['unit_ids'])
                or any(value != 1 for value in units.values())):
            return None
        checker = FreshnessChecker(hub)
        count = len(json.loads(plan['plan'])['records'])
        for index in range(count):
            row = db.execute('SELECT * FROM records WHERE id=?', (uid(binding['plan_id']+':'+str(index)),)).fetchone()
            if not row or row['source_id'] != source['id'] or row['revision'] != source['revision']:
                return None
            freshness = checker.verify_record(db, row, json.loads(row['payload']))
            if not freshness['current'] and freshness['reason'] != 'historical_superseded':
                return None
    return count


def apply_retry(hub, case, envelope):
    from memory_hub import uid
    from memory_io import FileLock

    if not isinstance(envelope, dict) or set(envelope) != {'binding', 'plan'}:
        raise ValueError('Retry requires a binding and local plan')
    with FileLock(hub.root / 'hub.lock', timeout=0):
        item = _case(hub, case)
        failure_at = item['receipt_finished_at']
        with _connect(hub, write=True) as review, review:
            review.executescript(SCHEMA)
            saved = review.execute('SELECT batch,completed_at FROM batch_retries WHERE finding_id=? AND failure_at=?',
                                   (case, failure_at)).fetchone()
        if saved:
            binding = json.loads(saved['batch'])
            if envelope['binding'] != {key: value for key, value in binding.items() if key != 'plan_id'}:
                raise ValueError('Plan binding does not match the staged retry')
            verified = _verified(hub, binding)
            if verified is not None:
                return _finish(hub, binding, verified, reused=True)
            if saved['completed_at']:
                raise ValueError('Previously completed retry no longer verifies')

        batch = _pending(hub, item)
        expected = _binding(case, item, batch)
        if envelope['binding'] != expected:
            raise ValueError('Plan binding does not match the current source and pending units')
        proposed = envelope['plan']
        if (not isinstance(proposed, dict) or set(proposed) != {'entities', 'records'}
                or not isinstance(proposed['records'], list)
                or any(not isinstance(record, dict) or not record.keys() <= RECORD_FIELDS
                       for record in proposed['records'])):
            raise ValueError('Plan must contain extraction fields only')
        plan = hub.select_evidence(proposed, hub.passages(batch), batch)
        plan = hub.validate(plan, batch)
        binding = {**expected, 'plan_id': uid(':'.join(expected['unit_ids']))}
        with hub.connect() as db:
            existing = db.execute('SELECT * FROM plans WHERE id=?', (binding['plan_id'],)).fetchone()
            if existing:
                if (existing['source_id'] != binding['source_id'] or existing['revision'] != binding['revision']
                        or json.loads(existing['unit_ids']) != binding['unit_ids']
                        or json.loads(existing['plan']) != plan or existing['applied']):
                    raise ValueError('An incompatible extraction plan already exists')
            else:
                db.execute('INSERT INTO plans VALUES(?,?,?,?,?,0,?)',
                           (binding['plan_id'], binding['source_id'], binding['revision'],
                            _dump(binding['unit_ids']), _dump(plan), _now()))
        with _connect(hub, write=True) as review, review:
            review.execute('INSERT OR IGNORE INTO batch_retries VALUES(?,?,?,NULL)',
                           (case, failure_at, _dump(binding)))
        # Recheck the actual file before applying; do not infer freshness from SQL alone.
        with hub.read_connect() as db:
            source = _source(hub, db, binding['source_id'])
            if source['revision'] != binding['revision']:
                raise ValueError('Source revision changed before commit')
        hub.apply(binding['plan_id'], batch, plan)
        verified = _verified(hub, binding)
        if verified is None:
            raise ValueError('Commit has not passed retry verification')
        return _finish(hub, binding, verified, reused=False)


def _finish(hub, binding, count, *, reused):
    with _connect(hub, write=True) as review, review:
        review.execute('UPDATE batch_retries SET completed_at=COALESCE(completed_at,?) '
                       'WHERE finding_id=? AND failure_at=?',
                       (_now(), binding['case'], binding['failure_at']))
        receipt = review.execute('SELECT completed_at FROM batch_retries WHERE finding_id=? AND failure_at=?',
                                 (binding['case'], binding['failure_at'])).fetchone()
    return {'status': 'verified', 'binding': binding, 'completed_at': receipt['completed_at'],
            'units_processed': len(binding['unit_ids']), 'records_verified': count,
            'reused_commit': reused, 'model_calls': 0}


def verified_recovery_keys(hub, queue, issues):
    recovered = set()
    for item in issues:
        if item.get('stage') != 'extract' or not item.get('source_id'):
            continue
        key = _issue_key(item)
        row = queue.execute('SELECT r.batch FROM batch_retries r JOIN findings f ON f.id=r.finding_id '
                            "WHERE f.lane='maintenance' AND f.issue_key=? AND r.failure_at=? "
                            'AND r.completed_at IS NOT NULL', (key, item['receipt_finished_at'])).fetchone()
        if row:
            try:
                binding = json.loads(row['batch'])
                if binding['source_id'] == item['source_id'] and _verified(hub, binding) is not None:
                    recovered.add(key)
            except (TypeError, ValueError, KeyError):
                pass
    return recovered
