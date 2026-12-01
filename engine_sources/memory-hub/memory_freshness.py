"""Per-operation bounded verification of indexed memory evidence against source files."""
from datetime import datetime
import json
from pathlib import Path

MAX_SOURCE_BYTES = 8 * 1024 * 1024
READ_BUDGET = 32 * 1024 * 1024
MAX_TOTAL_SOURCE_BYTES = READ_BUDGET
MAX_BASE_DEPTH = 32
MAX_BASE_RECORDS = 64


def validity_bound(value):
    from memory_hub import normalized_time

    if value is None:
        return None
    normalized = normalized_time(value) if isinstance(value, str) else None
    if normalized is None:
        raise ValueError('Invalid record validity bound')
    return datetime.fromisoformat(normalized)


def effective_status(status, payload, instant):
    """Resolve a stored record status for a time within its declared window."""
    try:
        start, end = (validity_bound(payload.get(key)) for key in ('valid_from', 'valid_to'))
    except ValueError:
        return None
    if (start is not None and instant < start) or (end is not None and instant >= end):
        return None
    if status == 'superseded':
        if end is None or not payload.get('confirmation_source'):
            return None
        return 'confirmed'
    return status


def _decode(data):
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16')
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise UnicodeError('unsupported source encoding')


class FreshnessChecker:
    """Share source reads, budgets and basis validation across one read operation."""
    COUNTERS = ('checked_records', 'verified_records', 'stale_records', 'skipped_records',
        'checked_evidence', 'checked_sources', 'source_bytes_reserved', 'omitted_changed_sources',
        'omitted_unavailable_sources', 'omitted_outside_inputs', 'omitted_oversized_sources',
        'omitted_read_budget', 'rejected_basis', 'rejected_cycle', 'rejected_depth', 'budget_exhausted')

    def __init__(self, hub, audit=None, *, max_source_bytes=None, read_budget=None, validity_at=None):
        self.hub = hub
        self.validity_at = validity_at
        self.audit = audit if audit is not None else {}
        self.max_source_bytes = MAX_SOURCE_BYTES if max_source_bytes is None else max_source_bytes
        self.read_budget = READ_BUDGET if read_budget is None else read_budget
        self.cache = {}
        self.record_cache = {}
        self.skipped_ids = set()
        self._input_roots = [((hub.vault / item['path']).resolve(), item['kind']) for item in hub.config['inputs']]
        for key in self.COUNTERS:
            self.audit.setdefault(key, 0)
        self.audit.setdefault('notice', '')
        self.audit.setdefault('rescan_required', False)
        self.audit.setdefault('candidate_pool_incomplete', False)

    def snapshot(self):
        return {key: self.audit.get(key, 0) for key in self.COUNTERS} | {
            'notice': self.audit.get('notice', ''),
            'rescan_required': bool(self.audit.get('rescan_required', False)),
            'candidate_pool_incomplete': bool(self.audit.get('candidate_pool_incomplete', False)),
            'source_read_budget': self.read_budget,
            'max_source_bytes': self.max_source_bytes,
        }

    def _reject_source(self, reason):
        mapping = {'outside_inputs':'omitted_outside_inputs', 'oversized':'omitted_oversized_sources',
                   'budget':'omitted_read_budget', 'unavailable':'omitted_unavailable_sources',
                   'changed':'omitted_changed_sources'}
        key = mapping.get(reason)
        if key:
            self.audit[key] = self.audit.get(key, 0) + 1
        if reason in ('changed', 'unavailable', 'outside_inputs'):
            self.audit['rescan_required'] = True
            self.audit['notice'] = '来源无法确认当前；请显式重新扫描后再读。'
        elif reason in ('oversized', 'budget'):
            self.audit['budget_exhausted'] = self.audit.get('budget_exhausted', 0) + 1
            self.audit['notice'] = '来源读取预算已达上限；请缩小范围后重试。'

    def _reject_evidence(self, reason='evidence_database_mismatch'):
        self.audit['rejected_basis'] = self.audit.get('rejected_basis', 0) + 1
        self.audit['rescan_required'] = True
        self.audit['notice'] = '登记依据与数据库当前内容不一致；请显式重新扫描并人工复核。'

    def _reject_basis(self, reason):
        self.audit['rejected_basis'] = self.audit.get('rejected_basis', 0) + 1
        self.audit['notice'] = '工作流依据需要人工复核：' + reason

    def note_skipped(self, record_id):
        if record_id not in self.skipped_ids:
            self.skipped_ids.add(record_id)
            self.audit['skipped_records'] = self.audit.get('skipped_records', 0) + 1

    def _source(self, db, source_id, revision):
        key = (source_id, revision)
        if key in self.cache:
            return self.cache[key]
        self.audit['checked_sources'] = self.audit.get('checked_sources', 0) + 1
        source = db.execute('SELECT * FROM sources WHERE id=?', (source_id,)).fetchone()
        result = (False, 'source_missing')
        if not source or not source['present'] or source['revision'] != revision:
            result = (False, 'source_revision_stale')
            self._reject_source('changed')
        else:
            path = Path(source['path']).resolve()
            if (not path.is_relative_to(self.hub.vault) or path.is_relative_to(self.hub.output)
                or not any(kind == source['kind'] and (path == root or path.is_relative_to(root))
                           for root, kind in self._input_roots)):
                result = (False, 'source_outside_inputs')
                self._reject_source('outside_inputs')
            else:
                try:
                    before = path.stat()
                    if before.st_size > self.max_source_bytes:
                        result = (False, 'source_oversized')
                        self._reject_source('oversized')
                    elif self.audit.get('source_bytes_reserved', 0) + before.st_size + 1 > self.read_budget:
                        result = (False, 'source_read_budget')
                        self._reject_source('budget')
                    else:
                        self.audit['source_bytes_reserved'] = self.audit.get('source_bytes_reserved', 0) + before.st_size + 1
                        saved = db.execute('SELECT content FROM revisions WHERE source_id=? AND revision=?', key).fetchone()
                        with path.open('rb') as stream:
                            data = stream.read(before.st_size + 1)
                        after = path.stat()
                        if len(data) > before.st_size:
                            result = (False, 'source_changed')
                            self._reject_source('changed')
                            self.cache[key] = result
                            return result
                        disk = _decode(data)
                        current = (saved is not None and before.st_mtime_ns == after.st_mtime_ns == source['mtime_ns']
                            and before.st_size == after.st_size == source['size']
                            and len(data) == before.st_size and disk == saved['content'])
                        if current:
                            from memory_archive_sources import verify_archive_note

                            archive_issue = verify_archive_note(self.hub, path, source['project'], disk)
                            result = (False, archive_issue) if archive_issue else (True, 'current')
                        else:
                            result = (False, 'source_changed')
                            self._reject_source('changed')
                except (OSError, UnicodeError, ValueError):
                    result = (False, 'source_unavailable')
                    self._reject_source('unavailable')
        self.cache[key] = result
        return result

    def verify_source(self, db, source_id, revision):
        """Publicly verify one indexed source revision using this checker's cache."""
        if not isinstance(source_id, str) or not source_id.strip():
            return {'current': False, 'reason': 'source_id_invalid'}
        if isinstance(revision, bool) or not isinstance(revision, (str, int)):
            return {'current': False, 'reason': 'source_revision_invalid'}
        ok, reason = self._source(db, source_id, revision)
        return {'current': ok, 'reason': reason}

    def _verify(self, db, row, payload, active, validated, depth, visited):
        row = dict(row)
        if self.validity_at is not None:
            status = effective_status(row['status'], payload, self.validity_at)
            if status is None:
                return False, 'outside_validity_period'
            row['status'] = status
        rid = row['id']
        if rid in active:
            self.audit['rejected_cycle'] = self.audit.get('rejected_cycle', 0) + 1
            self.audit['notice'] = '工作流依据存在循环，需要人工复核。'
            return False, 'based_on_cycle'
        if depth > MAX_BASE_DEPTH:
            self.audit['rejected_depth'] = self.audit.get('rejected_depth', 0) + 1
            self.audit['notice'] = '工作流依据超过递归深度上限，需要人工复核。'
            return False, 'based_on_depth_limit'
        if rid in validated:
            return True, 'current'
        if rid not in visited:
            if len(visited) >= MAX_BASE_RECORDS:
                self._reject_basis('递归总量超过上限')
                return False, 'based_on_total_limit'
            visited.add(rid)
        if row.get('source_id'):
            registered = db.execute('SELECT present,revision FROM sources WHERE id=?', (row['source_id'],)).fetchone()
            if registered and (not registered['present'] or registered['revision'] != row['revision']):
                # The database already records this as an old revision; another scan cannot refresh it.
                return False, 'source_revision_stale'
        evidence = payload.get('evidence')
        if not isinstance(evidence, list) or not evidence:
            self._reject_evidence('missing_evidence')
            return False, 'missing_evidence'
        if 'session_evidence' in payload:
            from memory_archive_sources import verify_archive_quote

            if len(evidence) != 1 or not isinstance(evidence[0], dict):
                self._reject_evidence('archive_reference_invalid')
                return False, 'archive_reference_invalid'
            archive_reason = verify_archive_quote(self.hub, row.get('project'), payload['session_evidence'],
                                                  evidence[0].get('quote'))
            if archive_reason:
                self._reject_evidence(archive_reason)
                return False, archive_reason
        for proof in evidence:
            self.audit['checked_evidence'] = self.audit.get('checked_evidence', 0) + 1
            if not isinstance(proof, dict):
                self._reject_evidence()
                return False, 'evidence_database_mismatch'
            unit_id, quote, start = proof.get('unit_id'), proof.get('quote'), proof.get('start')
            unit = db.execute('SELECT u.*,s.path,s.kind AS source_kind,s.project AS source_project,'
                'u.source_id AS evidence_source_id,s.present,s.revision AS current_revision FROM units u JOIN sources s ON s.id=u.source_id '
                'WHERE u.id=?', (unit_id,)).fetchone()
            if not unit:
                self._reject_evidence()
                return False, 'evidence_database_mismatch'
            if not unit['present'] or unit['revision'] != unit['current_revision']:
                return False, 'source_revision_stale'
            if (unit['source_project'] != row.get('project')
                or not isinstance(quote, str) or not quote.strip() or type(start) is not int or start < 0
                or unit['content'][start:start + len(quote)] != quote
                or ('source_id' in proof and proof['source_id'] != unit['evidence_source_id'])
                or ('source_revision' in proof and proof['source_revision'] != unit['revision'])
                or ('revision' in proof and proof['revision'] != unit['revision'])
                or ('end' in proof and proof['end'] != start + len(quote))
                or (row.get('source_id') and (row['source_id'] != unit['source_id']
                                               or row['revision'] != unit['revision']))):
                self._reject_evidence()
                return False, 'evidence_database_mismatch'
            current, reason = self._source(db, unit['source_id'], unit['revision'])
            if not current:
                return False, reason
        basis = payload.get('based_on', [])
        if not isinstance(basis, list) or len(basis) > MAX_BASE_RECORDS:
            self._reject_basis('依据格式或数量无效')
            return False, 'based_on_limit'
        for parent_id in basis:
            parent = db.execute('SELECT * FROM records WHERE id=?', (parent_id,)).fetchone()
            if not parent or parent['project'] != row.get('project'):
                self._reject_basis('父记录未确认或不属于当前项目')
                return False, 'based_on_not_confirmed_same_project'
            try:
                parent_payload = json.loads(parent['payload'])
            except (TypeError, ValueError):
                self._reject_basis('父记录载荷无效')
                return False, 'based_on_payload_invalid'
            if not isinstance(parent_payload, dict):
                self._reject_basis('父记录载荷无效')
                return False, 'based_on_payload_invalid'
            status = (effective_status(parent['status'], parent_payload, self.validity_at)
                      if self.validity_at is not None else parent['status'])
            if status != 'confirmed':
                self._reject_basis('父记录未确认或在该时点无效')
                return False, 'based_on_not_confirmed_same_project'
            ok, reason = self._verify(db, dict(parent), parent_payload, active | {rid}, validated, depth + 1, visited)
            if not ok:
                return False, reason
        validated.add(rid)
        if row.get('status') == 'superseded':
            return False, 'historical_superseded'
        return True, 'current'

    def verify_record(self, db, row, payload=None):
        rid = row['id']
        if rid in self.record_cache:
            return self.record_cache[rid]
        self.audit['checked_records'] = self.audit.get('checked_records', 0) + 1
        payload = payload if payload is not None else row
        if not isinstance(payload, dict):
            self._reject_evidence('record_payload_invalid')
            result = {'current': False, 'reason': 'record_payload_invalid'}
            self.audit['stale_records'] = self.audit.get('stale_records', 0) + 1
            self.record_cache[rid] = result
            return result
        ok, reason = self._verify(db, row, payload, set(), set(), 0, set())
        key = 'verified_records' if ok else 'stale_records'
        self.audit[key] = self.audit.get(key, 0) + 1
        result = {'current': ok, 'reason': reason}
        self.record_cache[rid] = result
        return result
