"""Read individual resident memory entries explicitly selected for a local client."""

from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

from memory_sensitive import contains_credential


SOURCES = ('USER', 'MEMORY')
MAX_ENTRIES = 8
MAX_CHARS = 320
FINGERPRINT = re.compile(r'[0-9a-f]{64}')


def active_entries(home: Path, *, include_validity=False):
    from memory_entry_ledger import ambiguous_labels, classify, current_entries, fold, key_of, load_events

    directory = home / 'memories'
    items = current_entries(directory, strict=True)
    ambiguous = ambiguous_labels([text for _, text in items])
    keys = [key_of(text, ambiguous) for _, text in items]
    occurrences = Counter(keys)
    events = load_events(directory / '.entry_ledger.jsonl', strict=True)
    state = fold(events)
    removals = Counter(event['key'] for event in events if event['op'] == 'removed')
    active = {}
    for key, (source, text) in zip(keys, items):
        status = state.get(key)
        if (occurrences[key] != 1 or len(text) > MAX_CHARS or contains_credential(text) or not status
                or status['source'] != source or status['removed_at'] or not status['last_seen']
                or status['expired'] or status['age_days'] is None or status['age_days'] < 0
                or status['kind'] == 'heading' or status['kind'] != classify(text)):
            continue
        selection = (source.upper(), sha256(text.encode('utf-8')).hexdigest(), removals[key])
        active[selection] = {'source': f'{source.upper()}.md', 'text': text,
                             'kind': status['kind'], 'first_seen': status['first_seen'][:10],
                             'estimated': status['estimated']}
        if include_validity:
            ttl = status['ttl_days']
            cutoff = None
            if ttl is not None:
                # The ledger allows the entire last day in the publisher's local time.
                last_day = date.fromisoformat(status['first_seen'][:10]) + timedelta(days=ttl)
                cutoff = datetime.combine(last_day + timedelta(days=1), time.min).astimezone(timezone.utc)
            active[selection]['valid_to'] = cutoff.isoformat() if cutoff is not None else None
    return items, active


def preview(home: Path, source: str, position: int):
    items, active = active_entries(home)
    candidates = [text for item_source, text in items if item_source.upper() == source]
    if position <= 0 or position > len(candidates):
        raise ValueError('Unknown entry position')
    fingerprint = sha256(candidates[position - 1].encode('utf-8')).hexdigest()
    for (item_source, digest, removals), entry in active.items():
        if (item_source, digest) == (source, fingerprint):
            return {'selection': {'source': source, 'sha256': digest, 'removals': removals},
                    'entry': entry}
    raise ValueError('Entry is unavailable for selection')


def read_profile(home: Path, manifest: Path, *, include_validity=False):
    with manifest.open('r', encoding='utf-8') as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError('Selection file is too large')
    entries = json.loads(raw)
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise ValueError('Expected a bounded list of selections')
    approved = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.keys() != {'source', 'sha256', 'removals'}:
            raise ValueError('Invalid selection fields')
        source, digest, removals = entry['source'], entry['sha256'], entry['removals']
        if (source not in SOURCES or not isinstance(digest, str) or not FINGERPRINT.fullmatch(digest)
                or type(removals) is not int or removals < 0 or (source, digest) in approved):
            raise ValueError('Invalid or duplicate selection')
        approved[source, digest] = removals
    _, active = active_entries(home, include_validity=include_validity) if approved else ([], {})
    results = [active[source, digest, removals] for (source, digest), removals in approved.items()
               if (source, digest, removals) in active]
    return {'status': 'available', 'entries': results, 'unavailable_entries': len(approved) - len(results)}
