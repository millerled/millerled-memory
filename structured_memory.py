"""Portable views over the existing source-checked Memory Hub records."""

from datetime import datetime, time
from html import escape
from pathlib import Path
import re
from uuid import NAMESPACE_URL, uuid5

from memory_handoff import handoff_age


REQUEST_START = re.compile(
    r'^\s*(?:(?:请(?:你)?|麻烦(?:你)?|能(?:不能)?|可以)?帮我|我想)\s*'
    r'(?:回忆|确认|查询|查|看看|看|找)(?:一?下)?[，,：:\s]*'
)
QUESTION_END = re.compile(
    r'(?:是什么(?:来着|呢|吗)?|是怎么定的(?:来着|呢)?|是什么样的(?:来着|呢)?|来着)[。？?\s]*$'
)
DATED_CATEGORIES = {'decision', 'preference', 'workflow'}


def question_anchor(text):
    """Remove a narrow request frame. Preserve dates, qualifiers and entity text."""
    if not text or not re.search(r'[\u3400-\u9fff]', text):
        return None
    anchor = REQUEST_START.sub('', text, count=1)
    cleaned = QUESTION_END.sub('', anchor, count=1)
    if cleaned == text:
        return None
    anchor = cleaned.strip(' \t\r\n，,。？！?！；;')
    if not 3 <= len(anchor) <= 80 or anchor in {'这个问题', '那个问题', '那件事情', '一件事情'}:
        return None
    return anchor


def validity_bound(value):
    from memory_freshness import validity_bound as normalized_bound

    return normalized_bound(value)


def contains_instant(start, end, instant):
    lower, upper = validity_bound(start), validity_bound(end)
    return (lower is None or lower <= instant) and (upper is None or instant < upper)


def effective_window(record, instant):
    historical = record.get('status') == 'superseded'
    if not (record.get('source_freshness') or {}).get('current') or not (
        record.get('status') == 'confirmed' or (historical and record.get('confirmation_source'))
    ) or record.get('event_status') == 'planned' or record.get('claim_type') in ('feeling', 'inference'):
        return None
    start = record.get('valid_from')
    end = record.get('valid_to')
    if (record.get('supersedes') and start is None) or (historical and end is None):
        return None
    basis = 'effective_from' if start is not None else 'observed_at' if record.get('observed_at') else 'occurred_at'
    start = start if start is not None else record.get(basis)
    if start is None:
        return None
    try:
        if contains_instant(start, end, instant):
            return {'from': start, 'to': end, 'basis': basis}
    except ValueError:
        return None
    return None


def history_evidence_checker(hub, instant):
    from memory_freshness import FreshnessChecker

    return FreshnessChecker(hub, validity_at=instant)


class StructuredRecallHub:
    """Keep workflow material out of ordinary reuse and support the Chinese retry."""

    def __init__(self, hub, *, include_workflow_material=False, include_handoff=True,
                 effective_at=None, confirmed_only=False):
        self.hub = hub
        self.include_workflow_material = include_workflow_material
        self.include_handoff = include_handoff
        self.effective_at = effective_at
        self.confirmed_only = confirmed_only
        self.effective_matches = {}
        self.effective_conflicts = set()
        self.incomplete_effective_search = False
        self.incomplete_confirmed_search = False

    def __getattr__(self, name):
        return getattr(self.hub, name)

    def handoff(self, project):
        handoff = self.hub.handoff(project) if self.include_handoff else None
        if handoff:
            return {**handoff, **handoff_age(handoff['updated_at'])}
        return handoff

    def _query(self, text, search_mode, **scope):
        if self.effective_at is not None:
            return self._effective_query(text, search_mode, **scope)
        confirmed_workflow = (scope.get('view') == 'facts' and scope.get('kinds') == ['workflow']
                              and not self.include_workflow_material)
        if not (self.confirmed_only or confirmed_workflow):
            return self.hub.query(text, search_mode=search_mode, **scope)
        # Filter before the per-category cap. A page of source material must
        # not push out older confirmed workflows in the same query scope.
        limit = scope.pop('limit', 20)
        records = self.hub.query(text, search_mode=search_mode, limit=1000, **scope)
        freshness = scope.get('freshness')
        audit = freshness.snapshot() if freshness else {}
        if len(records) == 1000 or audit.get('budget_exhausted') or audit.get('candidate_pool_incomplete'):
            self.incomplete_confirmed_search = True
        return [row for row in records if row['status'] == 'confirmed'][:limit]

    def _effective_query(self, text, search_mode, *, limit=20, **scope):
        from memory_hub import ZONE

        rows = self.hub.query(text, search_mode=search_mode, include_history=True, limit=1000, **scope)
        freshness = scope.get('freshness')
        if len(rows) == 1000 or (freshness and freshness.snapshot()['budget_exhausted']):
            self.incomplete_effective_search = True
            return []
        instant = datetime.combine(self.effective_at, time.min, ZONE)
        groups = {}
        for row in rows:
            # Historical answers require the named topic in the record, even after question framing is removed.
            channels = (row.get('retrieval_match') or {}).get('channels', ())
            if 'exact_phrase' not in channels:
                continue
            window = effective_window(row, instant)
            if window is None:
                continue
            key = (row['kind'], row['title'].strip().casefold(), tuple(row.get('resolved_entities', ())))
            groups.setdefault(key, []).append((row, window))
        matches = []
        for key, items in groups.items():
            if len({row['statement'] for row, _ in items}) > 1:
                self.effective_conflicts.add(key)
                continue
            for row, window in items:
                self.effective_matches[row['id']] = window
                matches.append(row)
        return matches[:limit]

    def query(self, text=None, *, search_mode='lexical', **scope):
        if search_mode != 'lexical-zh':
            return self._query(text, search_mode, **scope)
        records = self._query(text, 'lexical', **scope)
        anchor = question_anchor(text) if not records else None
        if not anchor:
            return records
        recovered = self._query(anchor, 'literal', **scope)
        for row in recovered:
            match = row.get('retrieval_match') or {}
            # The original "literal" mode can also match by entity. This lane
            # requires the whole anchor, keeping a broad identity hit out.
            if 'exact_phrase' not in match.get('channels', ()):
                continue
            match['channels'].append('question_frame_fallback')
            records.append(row)
        return records


def recall_packet(hub, text=None, *, include_workflow_material=False, include_handoff=None,
                  effective_at=None, confirmed_only=False, **options):
    from memory_views import memory_packet, serialized_chars

    if confirmed_only and (include_workflow_material or set(options.get('categories') or ()) & {'feelings', 'candidates'}):
        raise ValueError('Confirmed recall excludes review material')
    options.setdefault('search_mode', 'lexical-zh')
    if include_handoff is None:
        include_handoff = not (text and text.strip())
    if effective_at is not None:
        from memory_hub import ZONE

        if not options.get('project') or not options['project'].strip() or not text or not text.strip():
            raise ValueError('Historical recall needs an explicit project and a topic')
        if effective_at > datetime.now(ZONE).date():
            raise ValueError('Historical recall only accepts today or an earlier date')
        categories = options.get('categories')
        if categories is not None and any(category not in DATED_CATEGORIES for category in categories):
            raise ValueError('Historical recall supports decision, preference and workflow')
        options['categories'] = sorted(DATED_CATEGORIES) if categories is None else categories
        if options['search_mode'] not in ('literal', 'lexical', 'lexical-zh'):
            raise ValueError('Historical recall needs a literal or lexical topic')
        options['freshness'] = history_evidence_checker(hub, datetime.combine(effective_at, time.min, ZONE))
    view = StructuredRecallHub(hub, include_workflow_material=include_workflow_material,
                               include_handoff=include_handoff and not (confirmed_only or effective_at is not None),
                               effective_at=effective_at, confirmed_only=confirmed_only)
    packet = memory_packet(view, text, **options)
    if effective_at is None and not confirmed_only:
        return packet

    meta = packet['meta']
    meta.update(confirmed_only=True, handoff_basis=None)
    if confirmed_only and effective_at is None:
        meta['confirmed_search_incomplete'] = view.incomplete_confirmed_search
    if effective_at is not None:
        packet['scope']['effective_at'] = effective_at.isoformat()
        meta.update(current_only=False, temporal_conflicts=len(view.effective_conflicts),
                    temporal_search_incomplete=view.incomplete_effective_search)
        for records in packet['categories'].values():
            for record in records:
                record['validity'] = view.effective_matches[record['id']]

    while True:
        meta['returned_records'] = sum(map(len, packet['categories'].values()))
        if effective_at is not None:
            meta['temporal_result'] = ('incomplete' if view.incomplete_effective_search else
                                       'conflicting' if view.effective_conflicts else
                                       'supported' if meta['returned_records'] else 'insufficient')
        for _ in range(3):
            meta['serialized_chars'] = serialized_chars(packet)
        if meta['serialized_chars'] <= meta['max_chars']:
            return packet
        group = max(packet['categories'].values(), key=len, default=[])
        if not group:
            raise ValueError('Scope metadata alone exceeds the requested character budget')
        group.pop()
        meta['omitted_for_budget'] += 1


KIND_LABELS = {'event': '事件', 'relation': '关系', 'experience': '工作经历',
               'decision': '决策', 'preference': '偏好', 'workflow': '工作流'}
STATUS_LABELS = {'confirmed': '已确认', 'reported': '原文陈述', 'source': '来源材料'}


def _text(value):
    return escape(' '.join(str(value or '').split()), quote=False).translate(
        str.maketrans({'[': '&#91;', ']': '&#93;', '*': '&#42;', '`': '&#96;', '_': '&#95;'})
    )


def publish_structured(hub, project):
    """Write a scoped Markdown view without quoted evidence or session data."""
    project = project.strip()
    if not project:
        raise ValueError('Project is required for the sync view')
    rows = hub.query(project=project, view='facts', limit=1000)
    if len(rows) == 1000:
        # Avoid publishing a partial list that looks complete.
        raise ValueError('More records than the project view can cover')
    lines = ['# ' + _text(project) + ' · 结构化记忆', '',
             '当前有效的结构化记录。来源材料保留原有状态，计划日期仅供参考。', '']
    sections = [(title, [row for row in rows if row['kind'] == kind])
                for kind, title in KIND_LABELS.items() if kind != 'workflow']
    workflows = [row for row in rows if row['kind'] == 'workflow']
    sections.extend([
        ('可复用工作流', [row for row in workflows if row['status'] == 'confirmed']),
        ('待确认的工作流材料', [row for row in workflows if row['status'] != 'confirmed']),
    ])
    for title, section in sections:
        if not section:
            continue
        lines.extend([f'## {title}', ''])
        for row in section:
            label = STATUS_LABELS.get(row['status'], _text(row['status']))
            statement = _text(row.get('statement'))
            name = _text(row['title'])
            lines.append(f'- **{name}** · {label}' + (f' · {statement}' if statement != name else ''))
            fields = []
            for field, caption in (('occurred_at', '发生'), ('observed_at', '观察'), ('planned_at', '计划')):
                if row.get(field):
                    fields.append(f'{caption} {_text(row[field])}')
            if row.get('note_path'):
                note = Path(row['note_path']).resolve()
                if note.is_relative_to(hub.vault.resolve()) and note.is_file():
                    relative = note.relative_to(hub.vault.resolve()).with_suffix('').as_posix()
                    if not any(char in relative for char in '[]|#\r\n'):
                        fields.append(f'[[{relative}|记录与依据]]')
            if fields:
                lines.append('  ' + ' · '.join(fields))
        lines.append('')
    if not rows:
        lines.append('当前范围内没有通过来源核验的记录。')
    digest = uuid5(NAMESPACE_URL, 'memory-hub/structured/' + project).hex[:12]
    path = hub.output / '跨端结构化' / hub.filename(project, digest)
    hub.write_generated(path, {'type': 'structured-sync-view', 'project': project}, '\n'.join(lines))
    return {'project': project, 'records': len(rows), 'note': str(path)}
