"""Find evidence and lineage problems for review without modifying records."""

from collections import Counter, defaultdict
import json
import sqlite3
import unicodedata


def _normalize(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def _cycles(edges):
    seen = set()
    for start in sorted(edges):
        path = {}
        node = start
        while node in edges and node not in seen and node not in path:
            path[node] = len(path)
            node = edges[node]
        if node in path:
            yield sorted(list(path)[path[node]:])
        seen.update(path)


def inspect_memory(hub, *, project=None, limit=100):
    from memory_freshness import FreshnessChecker

    if (limit is not None and not 1 <= limit <= 500) or (project is not None and not project.strip()):
        raise ValueError('Supply a project or an explicit full scan, with issue limit 1–500')
    checker = FreshnessChecker(hub)
    issues = []

    def flag(kind, ids, action, **details):
        issues.append({'kind': kind, 'record_ids': sorted(ids), 'next_action': action, **details})

    with hub.read_connect() as db:
        db.execute('BEGIN')
        where, params = (' WHERE project=?', (project,)) if project is not None else ('', ())
        rows = {r['id']: r for r in db.execute('SELECT * FROM records' + where + ' ORDER BY id', params)}
        data = {}
        for rid, row in rows.items():
            try:
                payload = json.loads(row['payload'])
                if not isinstance(payload, dict):
                    raise ValueError('Expected record object')
            except (TypeError, ValueError):
                flag('invalid_record_payload', [rid], 'check_index_and_recover')
                continue
            data[rid] = payload

        current = 0
        groups = defaultdict(list)
        edges = {}
        for rid, payload in data.items():
            row = rows[rid]
            for field, reverse in (('superseded_by', 'supersedes'), ('supersedes', 'superseded_by')):
                target = payload.get(field)
                if target is None and not (field == 'superseded_by' and row['status'] == 'superseded'):
                    continue
                peer = rows.get(target) if isinstance(target, str) else None
                same_scope = peer and peer['project'] == row['project'] and peer['kind'] == row['kind']
                if field == 'superseded_by' and same_scope:
                    edges[rid] = target
                old = row if field == 'superseded_by' else peer
                if (not same_scope or old['status'] != 'superseded'
                        or data.get(target, {}).get(reverse) != rid):
                    flag('broken_correction_link', [rid], 'review_correction_evidence', edge=field)
            if row['status'] == 'superseded':
                continue
            try:
                freshness = checker.verify_record(db, row, payload)
            except (TypeError, ValueError, sqlite3.ProgrammingError):
                flag('invalid_evidence_fields', [rid], 'check_index_and_recover')
                continue
            if not freshness['current']:
                reason = freshness['reason']
                kind = 'invalid_workflow_basis' if reason.startswith('based_on_') else 'source_unverified'
                action = 'review_workflow_parents' if kind == 'invalid_workflow_basis' else 'recheck_source'
                details = {}
                if reason == 'based_on_not_confirmed_same_project':
                    problems = []
                    for parent_id in payload.get('based_on', []):
                        parent = db.execute('SELECT project,status FROM records WHERE id=?', (parent_id,)).fetchone()
                        if not parent:
                            problems.append({'problem': 'missing'})
                        elif parent['project'] != row['project']:
                            problems.append({'problem': 'outside_project'})
                        elif parent['status'] != 'confirmed':
                            problems.append({'problem': 'unconfirmed', 'record_id': parent_id,
                                             'status': parent['status']})
                    if problems:
                        details['parents'] = problems
                flag(kind, [rid], action, reason=reason, **details)
                continue
            current += 1
            statement = payload.get('statement')
            entities = payload.get('entities', [])
            claim = payload.get('claim_type')
            if (claim in ('feeling', 'inference') or not isinstance(statement, str) or not statement.strip()
                    or not isinstance(entities, list) or any(not isinstance(e, str) for e in entities)):
                continue
            key = (row['project'], row['kind'], _normalize(row['title']), tuple(sorted(set(entities))))
            if key[2]:
                groups[key].append((rid, _normalize(statement)))

        for cycle in _cycles(edges):
            flag('correction_cycle', cycle, 'review_correction_evidence')
        for cluster in groups.values():
            if len(cluster) < 2:
                continue
            kind = 'possible_conflict' if len({statement for _, statement in cluster}) > 1 else 'possible_duplicate'
            flag(kind, [rid for rid, _ in cluster], 'compare_sources_and_effective_dates')

        alias_issues = []
        if project is None:
            entities = {row[0] for row in db.execute('SELECT id FROM entities')}
            aliases = dict(db.execute('SELECT from_id,to_id FROM aliases'))
            alias_issues = [{'kind': 'broken_alias_link', 'entity_ids': [left],
                             'next_action': 'review_identity_evidence', 'record_ids': []}
                            for left, right in aliases.items() if left not in entities or right not in entities]
            alias_issues += [{'kind': 'alias_cycle', 'entity_ids': cycle,
                              'next_action': 'review_identity_evidence', 'record_ids': []}
                             for cycle in _cycles(aliases)]
        issues.extend(alias_issues)

    issues.sort(key=lambda item: (item['kind'], item['record_ids'], item.get('entity_ids', [])))
    source_audit = checker.snapshot()
    return {'project': project, 'records_scanned': len(rows), 'current_records': current,
            'historical_records': sum(r['status'] == 'superseded' for r in rows.values()),
            'issue_counts': dict(Counter(item['kind'] for item in issues)),
            'issues': issues[:limit], 'issues_omitted': 0 if limit is None else max(0, len(issues)-limit),
            'source_validation': source_audit, 'model_calls': 0, 'writes': 0}
