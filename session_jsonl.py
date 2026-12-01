"""Normalize explicitly selected Codex or Claude JSONL sessions.

This module reads transcript files only; it never copies or persists their contents.
Codex rollout identities use the physical JSONL line ordinal when records have no
message id. That identity is stable for append-only rollouts, not for rewritten files.
"""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path


def _timestamp(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Transcript message has no ISO timestamp')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError('Transcript message has invalid ISO timestamp') from exc
    if parsed.tzinfo is None:
        return value
    return parsed.astimezone(timezone.utc).isoformat()


def _text(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ''
    return '\n'.join(part['text'] for part in value
                     if isinstance(part, dict) and part.get('type') in ('text', 'Text')
                     and isinstance(part.get('text'), str) and part['text'].strip())


def _codex_message(payload, ordinal):
    kind = payload.get('type')
    if kind == 'item_completed':
        item = payload.get('item')
        if not isinstance(item, dict):
            return None
        if item.get('type') == 'UserMessage':
            return 'user', _text(item.get('content')), item.get('id') or f'line:{ordinal}'
        if item.get('type') == 'AgentMessage' and item.get('phase') in (None, 'final_answer'):
            return 'assistant', _text(item.get('content')), item.get('id') or f'line:{ordinal}'
    elif kind == 'user_message' or (kind == 'agent_message' and payload.get('phase') in (None, 'final_answer')):
        return ('user' if kind == 'user_message' else 'assistant', _text(payload.get('message')),
                payload.get('id') or f'line:{ordinal}')
    return None


@dataclass
class TranscriptCursor:
    session_id: str | None = None
    position: int = 0
    ordinal: int = 0
    identity: tuple[int, int] | None = None
    project_turn: str | None = None
    outside_project: bool = False


def _project_matches(value, project):
    return isinstance(value, str) and Path(value).is_absolute() and Path(value).resolve() == project


def _codex_subagent(payload):
    source = payload.get('source')
    return source == 'subagent' or (isinstance(source, dict) and 'subagent' in source)


def codex_archive(path):
    return Path(path).name.lower().endswith('.jsonl.zst')


@contextmanager
def _transcript_stream(file, compressed):
    if not compressed:
        yield file
        return
    try:
        from backports.zstd import ZstdError, ZstdFile
    except ImportError as exc:
        raise ValueError('Compressed Codex transcripts require the backports.zstd dependency') from exc
    try:
        with ZstdFile(file) as stream:
            yield stream
    except (EOFError, ZstdError) as exc:
        raise ValueError('Invalid or incomplete compressed Codex transcript') from exc


def iter_agent_turns(path, format, namespace, *, cursor=None, live=False, project=None, source=None, through=None):
    """Yield canonical turns from one transcript, optionally reading its appended lines."""
    if format not in ('codex', 'claude') or not isinstance(namespace, str) or not namespace.strip():
        raise ValueError('Select format codex/claude and a non-empty namespace')
    path = Path(path)
    compressed = codex_archive(path)
    if compressed and (format != 'codex' or project is None or live or cursor is not None
                       or source is not None or through is not None):
        raise ValueError('Select a project for one-shot import of a compressed Codex transcript')
    cursor = cursor if cursor is not None else TranscriptCursor()
    session_id, position, ordinal = cursor.session_id, cursor.position, cursor.ordinal
    project_turn, outside_project = cursor.project_turn, cursor.outside_project
    if outside_project:
        return
    with (path.open('rb') if source is None else nullcontext(source)) as file, _transcript_stream(file, compressed) as stream:
        stat = os.fstat(file.fileno())
        identity = (stat.st_dev, stat.st_ino)
        if cursor.identity is not None and (identity != cursor.identity or stat.st_size < position):
            raise ValueError('Transcript was replaced or truncated during append-only collection')
        stream.seek(position)
        while through is None or position < through:
            line = stream.readline(-1 if through is None else through - position)
            if not line:
                break
            if live and not line.endswith(b'\n'):
                break
            position += len(line)
            ordinal += 1
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError(f'Malformed transcript JSONL line {ordinal}') from exc
            if not isinstance(record, dict):
                raise ValueError(f'Invalid transcript record at line {ordinal}')
            if format == 'codex':
                payload = record.get('payload')
                if record.get('type') == 'session_meta':
                    if project is not None and (not isinstance(payload, dict)
                                                or not _project_matches(payload.get('cwd'), project)
                                                or _codex_subagent(payload)):
                        outside_project = True
                        break
                    sid = payload.get('id') if isinstance(payload, dict) else None
                    if not isinstance(sid, str) or not sid.strip() or (session_id and session_id != sid):
                        raise ValueError(f'Missing or mismatched Codex session id at line {ordinal}')
                    session_id = sid
                    continue
                if session_id is None:
                    raise ValueError(f'Codex session_meta must precede messages (line {ordinal})')
                if project is not None and record.get('type') == 'turn_context':
                    project_turn = None
                    if isinstance(payload, dict) and _project_matches(payload.get('cwd'), project):
                        turn = payload.get('turn_id')
                        if isinstance(turn, str) and turn.strip():
                            project_turn = turn
                if record.get('type') != 'event_msg' or not isinstance(payload, dict):
                    continue
                if project is not None and (project_turn is None or payload.get('turn_id') != project_turn):
                    continue
                message = _codex_message(payload, ordinal)
                if message is None:
                    continue
                speaker, content, turn_id = message
            else:
                if record.get('type') not in ('user', 'assistant'):
                    continue
                if record.get('isSidechain') or record.get('isMeta') or record.get('sidechain'):
                    continue
                if project is not None and not _project_matches(record.get('cwd'), project):
                    continue
                message = record.get('message')
                content = _text(message.get('content') if isinstance(message, dict) else None)
                if not content.strip():
                    continue
                sid = record.get('sessionId')
                if not isinstance(sid, str) or not sid.strip() or (session_id and session_id != sid):
                    raise ValueError(f'Missing or mismatched Claude sessionId at line {ordinal}')
                session_id = sid
                speaker = record['type']
                turn_id = record.get('uuid')
            if content.strip():
                if not isinstance(turn_id, str) or not turn_id.strip():
                    raise ValueError(f'Transcript message has invalid identity at line {ordinal}')
                yield {'namespace': namespace, 'session_id': session_id, 'turn_id': turn_id,
                       'ordinal': ordinal, 'observed_at': _timestamp(record.get('timestamp')),
                       'speaker': speaker, 'content': content}
        if compressed:
            if not outside_project and session_id is None:
                raise ValueError('Compressed Codex transcript has no session metadata')
            finished = os.fstat(file.fileno())
            if (finished.st_size, finished.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
                raise ValueError('Compressed Codex transcript changed while it was being read')
    cursor.position, cursor.ordinal, cursor.session_id = position, ordinal, session_id
    cursor.identity = identity
    cursor.project_turn, cursor.outside_project = project_turn, outside_project
