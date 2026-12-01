"""Audit legacy harvest citations and re-distill exact local user declarations."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from hermes_origins import available_fields, dialogue_issue, session_issue, verify_hermes_turn
from memory_sensitive import contains_credential, hermes_credential_ids
from session_distillation import FENCE, declarations


ZONE = timezone(timedelta(hours=8))
MAX_NOTE_BYTES = 8 * 1024 * 1024
REVIEW_LIMIT = 100
MARKER = re.compile(r'^<!-- hermes-harvest:([^\s:]+:\d+:\d+) -->\r?$', re.MULTILINE)
HEADER = re.compile(
    r'\n(?:<!-- hermes-harvest-observed: (?P<observed>[^\r\n]*) -->\r?\n)?'
    r'\r?\n> \[!note\] 自动沉淀\r?\n\r?\n'
    r'来源：Hermes 对话 `(?P<session>[^\r\n`]+)`；消息 (?P<ids>[0-9, ]+)；'
    r'记录于 (?P<recorded>[^。\r\n]+)。(?=\r?$)', re.MULTILINE)


class CandidateSelectionUnavailable(ValueError):
    """The requested candidate is no longer available in the selected scope."""


def selection_code(locator, source, body):
    return sha256(json.dumps(['harvest-review-v1', locator, source, body], sort_keys=True,
                             separators=(',', ':'), ensure_ascii=True).encode('ascii')).hexdigest()


class ReviewOutput:
    """Collect one bounded view of declarations as they are checked."""

    def __init__(self, mode, *, offset=0, selection=None):
        self.mode, self.offset, self.selection = mode, offset, selection
        self.items = []
        self.available = self.omitted_for_credentials = 0

    def record(self, candidate, body, note, source_scope):
        if self.mode == 'preview':
            if len(self.items) < REVIEW_LIMIT:
                self.items.append(candidate)
            return
        if contains_credential(note):
            self.omitted_for_credentials += 1
            return
        self.available += 1
        if self.mode == 'index' and (self.available <= self.offset or len(self.items) >= REVIEW_LIMIT):
            return
        locator = {'note': note, 'source_scope': source_scope, 'kind': candidate['kind'],
                   'observed_at': candidate['observed_at']}
        source = candidate['source']
        token = selection_code(locator, source, body)
        if self.mode == 'index':
            self.items.append({**locator, 'selection': token, 'review_due': candidate['review_due']})
        elif token == self.selection:
            self.items.append({**candidate, **locator, 'selection': token})

    def page(self):
        next_offset = self.offset + len(self.items)
        remaining = max(self.available - next_offset, 0)
        return {'candidates': self.items, 'offset': self.offset, 'total': self.available,
                'next_offset': next_offset if remaining else None, 'omitted_for_limit': remaining,
                'omitted_for_credentials': self.omitted_for_credentials}


class SourceSnapshot:
    """Verify and scan native dialogue within a single read transaction."""

    def __init__(self, db):
        self.db = db
        session_cols = {row[1] for row in db.execute('PRAGMA table_info(sessions)')}
        message_cols = {row[1] for row in db.execute('PRAGMA table_info(messages)')}
        if 'id' not in session_cols or not {'id', 'session_id', 'role', 'content', 'timestamp'} <= message_cols:
            raise ValueError('Unsupported Hermes source schema')
        self.session_fields = available_fields(session_cols, ('hidden', 'source', 'parent_session_id'))
        self.message_fields = available_fields(message_cols, ('active', 'compacted', 'display_kind', '_compressed_summary'))

    def check(self, sid, ids, recorded, stored_observed):
        session = self.db.execute('SELECT ' + self.session_fields + ' FROM sessions WHERE id=?', (sid,)).fetchone()
        if issue := session_issue(session):
            return issue, [], None
        messages = []
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            placeholders = ','.join('?' for _ in chunk)
            messages.extend(self.db.execute(
                'SELECT id,role,content,timestamp,' + self.message_fields +
                ' FROM messages WHERE session_id=? AND id IN (' + placeholders + ') ORDER BY id',
                (sid, *chunk)))
        if len(messages) != len(ids):
            return 'missing_source', [], None
        issues = {dialogue_issue(row) for row in messages}
        if 'rewound_source' in issues:
            return 'rewound_source', [], None
        if 'outside_dialogue' in issues:
            return 'outside_dialogue', [], None
        if hermes_credential_ids(self.db, ids):
            return 'credential_source', [], None
        try:
            if recorded.tzinfo is None:
                raise ValueError('Missing evidence time')
            dates = [observed_time(row) for row in messages]
            observed = max(dates)
            if observed > recorded:
                raise ValueError('Evidence time is after the receipt')
        except (ValueError, OverflowError, OSError):
            return 'time_unverified', [], None
        if stored_observed is not None and stored_observed != observed.isoformat():
            return 'observation_changed', [], None
        return 'eligible', list(zip(messages, dates)), observed

    def earlier_user_messages(self, sid, cutoff, cited, excluded):
        """Use the same message checks for uncited turns before a verified anchor."""
        cutoff_id, cutoff_time = cutoff
        after = 0
        while rows := self.db.execute(
                'SELECT id,role,content,timestamp,' + self.message_fields + ' FROM messages '
                "WHERE session_id=? AND role='user' AND id>? AND id<? AND timestamp<=? ORDER BY id LIMIT 400",
                (sid, after, cutoff_id, cutoff_time)).fetchall():
            after = rows[-1]['id']
            eligible = []
            for row in rows:
                if row['id'] in cited:
                    continue
                issue = dialogue_issue(row)
                if issue:
                    excluded[issue] += 1
                    continue
                try:
                    stamp = observed_time(row)
                except (ValueError, OverflowError, OSError):
                    excluded['time_unverified'] += 1
                    continue
                eligible.append((row, stamp))
            sensitive = hermes_credential_ids(self.db, (row['id'] for row, _ in eligible))
            excluded['credential_source'] += len(sensitive)
            yield from ((row, stamp) for row, stamp in eligible if row['id'] not in sensitive)


def observed_time(row):
    if type(row['timestamp']) not in (int, float):
        raise ValueError('Missing evidence time')
    return datetime.fromtimestamp(row['timestamp'], ZONE)


def collect_declarations(row, timestamp, day, sid, counts, stats, review, note, source_scope):
    if timestamp.date() > day:
        stats['review_messages_after_as_of'] += 1
        return
    for kind, quote, start in declarations(row['content']):
        age = (day - timestamp.date()).days
        due = kind in ('decision', 'workflow') and age >= 180
        counts[kind] += 1
        stats['review_declarations_due'] += due
        if review is not None:
            candidate = {'kind': kind, 'status': 'needs_review', 'quote': quote,
                         'observed_at': timestamp.isoformat(), 'age_days': age, 'review_due': due,
                         'source': {'session_id': sid, 'message_id': row['id'],
                                    'content_start': start, 'content_end': start + len(quote)}}
            review.record(candidate, row['content'], note, source_scope)


def session_expansion(original, anchors, cited, day, include_review, shared_review):
    counts, stats, excluded = Counter(), Counter(), Counter()
    review = ReviewOutput('preview') if include_review else shared_review
    for sid, (message_id, cutoff_time, note) in sorted(anchors.items()):
        for row, stamp in original.earlier_user_messages(sid, (message_id, cutoff_time), cited, excluded):
            stats['eligible_user_messages'] += 1
            collect_declarations(row, stamp, day, sid, counts, stats, review, note, 'uncited')
    result = {'anchored_sessions': len(anchors), 'eligible_user_messages': stats['eligible_user_messages'],
              'excluded_by_reason': dict(sorted((reason, count) for reason, count in excluded.items() if count)),
              'review_declarations_by_kind': dict(sorted(counts.items())),
              'review_declarations_due': stats['review_declarations_due']}
    if include_review:
        result.update(review=review.items, review_truncated=sum(counts.values()) > len(review.items))
    return result


def references(text):
    markers, fence, offset = [], '', 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip(' ')
        boundary = FENCE.match(stripped.rstrip('\r\n')) if len(line) - len(stripped) <= 3 else None
        if fence:
            if boundary and boundary[1].startswith(fence) and not boundary[2].strip():
                fence = ''
        elif boundary:
            fence = boundary[1]
        elif marker := MARKER.match(text, offset):
            markers.append(marker)
        offset += len(line)
    if not markers:
        return
    counts = Counter(marker[1] for marker in markers)
    for marker in markers:
        header = HEADER.match(text, marker.end())
        if header is None or counts[marker[1]] != 1:
            yield None
            continue
        try:
            tokens = header['ids'].split(',')
            if len(tokens) > 1000 or any(not re.fullmatch(r'[1-9][0-9]{0,18}', item.strip()) for item in tokens):
                raise ValueError('Unsupported evidence IDs')
            ids = sorted({int(item) for item in tokens})
            if ids[-1] >= 2**63:
                raise ValueError('Unsupported evidence IDs')
            recorded = datetime.fromisoformat(header['recorded'])
        except ValueError:
            yield None
            continue
        yield header['session'], ids, recorded, header['observed']


def read_note(path):
    with path.open('rb') as stream:
        data = stream.read(MAX_NOTE_BYTES + 1)
    if len(data) > MAX_NOTE_BYTES:
        raise ValueError('Note exceeds audit read limit')
    return data.decode('utf-8-sig')


def harvest_paths(config):
    settings = json.loads(config.read_text(encoding='utf-8-sig'))
    home = (config.parent / settings.get('hermes_home', '..')).resolve()
    vault = (config.parent / settings['vault']).resolve()
    root = (vault / settings.get('harvest_output', 'Basic mem--led memory')).resolve()
    if not root.is_relative_to(vault) or root == vault:
        raise ValueError('Harvest directory must be inside the configured vault')
    return root, home / 'state.db'


def indexed_harvest_proposal(config, index, namespace, note, selection, expand):
    root, native = harvest_paths(config)
    chosen = audit(root, native, note=note, selection=selection, expand_cited_sessions=expand)['selected_review']
    origin = chosen['source']
    sid, turn_id = origin['session_id'], str(origin['message_id'])
    row = index.execute("SELECT content,observed_at,revision FROM turns WHERE namespace=? AND session_id=? "
                        "AND turn_id=? AND speaker='user'", (namespace, sid, turn_id)).fetchone()
    locator = {key: chosen[key] for key in ('note', 'source_scope', 'kind', 'observed_at')}
    if (row is None or selection_code(locator, origin, row['content']) != selection
            or datetime.fromisoformat(row['observed_at']) != datetime.fromisoformat(chosen['observed_at'])
            or not verify_hermes_turn(index, namespace, sid, turn_id, row['observed_at'], row['content'],
                                      expected_source=native)):
        raise CandidateSelectionUnavailable('Harvest selection does not match the current synchronized native message')
    source = {key: origin[key] for key in ('session_id', 'content_start', 'content_end')}
    source.update(namespace=namespace, turn_id=turn_id, revision=row['revision'])
    return [{'kind': chosen['kind'], 'quote': chosen['quote'], 'source': source}]


def audit(root, source, *, note=None, include_review=False, as_of=None, expand_cited_sessions=False,
          review_index=False, review_offset=0, selection=None):
    """Return aggregate metadata. An explicitly selected note can also yield original user excerpts."""
    root = Path(root).resolve(strict=True)
    source = Path(source).resolve(strict=True)
    if not root.is_dir() or not source.is_file():
        raise ValueError('Expected a local harvest directory and SQLite source')
    if (sum((bool(include_review), bool(review_index), selection is not None)) > 1
            or type(review_offset) is not int or review_offset < 0 or review_offset and not review_index):
        raise ValueError('Choose one review mode and an index offset only for the review index')
    if selection is not None and (note is None or not re.fullmatch(r'[0-9a-f]{64}', selection)):
        raise ValueError('Select one note and a valid review code')
    if note is not None:
        relative = Path(note)
        if relative.is_absolute():
            raise ValueError('Select a relative note path')
        selected = (root / relative).resolve(strict=True)
        if not selected.is_relative_to(root) or selected.suffix.lower() != '.md' or not selected.is_file():
            raise ValueError('Select a Markdown note in the harvest directory')
        files = (selected,)
    else:
        if include_review:
            raise ValueError('Original excerpts require one explicitly selected note')
        files = (path.resolve() for path in root.rglob('*.md') if path.is_file() and path.resolve().is_relative_to(root))
        if review_index:
            files = sorted(set(files))

    day = as_of or datetime.now(ZONE).date()
    blocks, stats, declarations_by_kind = Counter(), Counter(), Counter()
    shared_review = None
    if review_index:
        shared_review = ReviewOutput('index', offset=review_offset)
    elif selection is not None:
        shared_review = ReviewOutput('selected', selection=selection)
    review = ReviewOutput('preview') if include_review else shared_review
    seen, anchors = set(), {}
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        original = SourceSnapshot(db)
        for path in files:
            relative_note = path.relative_to(root).as_posix()
            try:
                text = read_note(path)
            except (OSError, UnicodeError, ValueError):
                stats['notes_unreadable'] += 1
                continue
            statuses = []
            observed_days = set()
            for ref in references(text):
                if ref is None:
                    statuses.append('malformed_citation')
                    continue
                sid, ids, recorded, stored = ref
                status, evidence, observed = original.check(sid, ids, recorded, stored)
                statuses.append(status)
                if status != 'eligible':
                    continue
                observed_day = observed.date()
                written_day = recorded.astimezone(ZONE).date()
                observed_days.add(observed_day)
                if observed_day != written_day:
                    stats['eligible_blocks_with_different_recording_day'] += 1
                if (written_day - observed_day).days >= 7:
                    stats['eligible_blocks_recorded_at_least_7_days_later'] += 1
                if any(row['active'] == 0 and row['compacted'] == 1 for row, _ in evidence):
                    stats['eligible_blocks_with_compacted_evidence'] += 1
                for row, timestamp in evidence:
                    if expand_cited_sessions and timestamp.date() <= day and row['id'] > anchors.get(sid, (0,))[0]:
                        anchors[sid] = row['id'], row['timestamp'], relative_note
                    if row['id'] in seen:
                        continue
                    seen.add(row['id'])
                    stats['unique_eligible_' + row['role'] + '_messages'] += 1
                    if row['role'] == 'user':
                        collect_declarations(row, timestamp, day, sid, declarations_by_kind, stats,
                                             review, relative_note, 'cited')
            if statuses:
                stats['notes_with_citations'] += 1
                stats['notes_with_multiple_observation_days'] += len(observed_days) > 1
                stats['notes_all_citations_eligible'] += set(statuses) == {'eligible'}
                blocks.update(statuses)
        uncited = session_expansion(original, anchors, seen, day, include_review,
                                    shared_review) if expand_cited_sessions else None
    result = {'status':'ok','note_scope':'selected' if note is not None else 'directory',
              'blocks':sum(blocks.values()),'block_statuses':dict(sorted(blocks.items())),
              'observations':dict(sorted(stats.items())), 'as_of':day.isoformat(),
              'review_declarations_by_kind':dict(sorted(declarations_by_kind.items())), 'model_calls':0}
    if include_review:
        result.update(review=review.items, review_truncated=sum(declarations_by_kind.values()) > len(review.items))
    if uncited is not None:
        result['uncited_session_messages'] = uncited
    if review_index:
        result['review_index'] = shared_review.page()
    if selection is not None:
        if len(shared_review.items) != 1:
            raise CandidateSelectionUnavailable('Review candidate changed or is outside the selected scope')
        result['selected_review'] = shared_review.items[0]
    return result
