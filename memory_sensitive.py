"""Recognize explicit credential values without rewriting source text."""

import re
from unicodedata import normalize


ASSIGNMENT_LABEL = (
    r'''(?:'''
    r'''(?<![a-z0-9])(?:[a-z0-9]{1,32}_){0,6}(?:password|passwd|passphrase|api[_ -]?key|client[_ -]?secret|'''
    r'''(?:access|refresh|auth)[_ -]?token)["'`]?[ \t]*[:=]|'''
    r'''(?:密码|口令|API[ \t]*密钥|访问令牌)["'`]?[ \t]*(?:[:=]|改成|改为|设置为|设为|是)'''
    r''')'''
)
ASSIGNMENT_VALUE = (
    r'''(?:"([^"\r\n]{1,160})"|'([^'\r\n]{1,160})'|`([^`\r\n]{1,160})`|'''
    r'''“([^”\r\n]{1,160})”|([a-z0-9_@+!~#%*\-][a-z0-9_./@+!~#%&*?\-]{0,159}))'''
)
WRAP = r'[ \t]*\r?\n[ \t]*'
VALUE_LINE_END = r'[ \t]*[,;。；]?[ \t]*(?=\r?$)'
ASSIGNMENT = re.compile(ASSIGNMENT_LABEL + r'[ \t]*' + ASSIGNMENT_VALUE, re.IGNORECASE)
WRAPPED_ASSIGNMENT = re.compile(ASSIGNMENT_LABEL + WRAP + ASSIGNMENT_VALUE + VALUE_LINE_END,
                                re.IGNORECASE | re.MULTILINE)
INERT_VALUES = {'none', 'null', 'true', 'false', 'redacted', 'removed', '已隐藏', '已省略'}
AUTH_LABEL = r'\bauthorization[ \t]*:[ \t]*(?:bearer|basic)'
AUTH_VALUE = r'[a-z0-9_.~+/-]{4,}={0,2}'
WRAPPED_AUTH = re.compile(AUTH_LABEL + WRAP + AUTH_VALUE + VALUE_LINE_END, re.IGNORECASE | re.MULTILINE)
VALUE_LINE_SHAPE = re.compile('(?:' + ASSIGNMENT_VALUE + '|' + AUTH_VALUE + ')' + VALUE_LINE_END, re.IGNORECASE)
STRUCTURED_CREDENTIAL = re.compile(
    r'-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|'
    + AUTH_LABEL + r'[ \t]+' + AUTH_VALUE + '|'
    r'\b[a-z][a-z0-9+.-]*://[^\s:/@<>"]+:[^\s/@<>"]+@|'
    r'\b(?:gh[pousr]_[a-z0-9]{30,}|github_pat_[a-z0-9_]{50,})\b',
    re.IGNORECASE,
)
# Application archive slots store excerpts, with part numbers rather than dialogue order.
TURN_HAS_CREDENTIAL = '''(CASE WHEN contains_credential(t.content) THEN 1
    WHEN t.speaker IN ('user','assistant') AND t.turn_id NOT GLOB 'codex-app:*' AND starts_credential_value(t.content)
    THEN COALESCE((
        SELECT CASE WHEN p.speaker IN ('user','assistant') AND p.turn_id NOT GLOB 'codex-app:*'
                    THEN contains_credential_pair(p.content,t.content) ELSE 0 END
        FROM turns p WHERE p.namespace=t.namespace AND p.session_id=t.session_id
          AND (p.ordinal,p.turn_id)<(t.ordinal,t.turn_id)
        ORDER BY p.ordinal DESC,p.turn_id DESC LIMIT 1),0) ELSE 0 END)'''


def contains_credential(text):
    """Return a local, conservative finding. Findings contain no matched value."""
    if not isinstance(text, str) or not text:
        return False
    if not text.isascii():
        text = normalize('NFKC', text)
    if STRUCTURED_CREDENTIAL.search(text) or has_assigned_value(ASSIGNMENT, text):
        return True
    return '\n' in text and (bool(WRAPPED_AUTH.search(text)) or has_assigned_value(WRAPPED_ASSIGNMENT, text))


def has_assigned_value(pattern, text):
    for match in pattern.finditer(text):
        value = next(part for part in match.groups() if part is not None).strip()
        if value and value.casefold() not in INERT_VALUES and not value.startswith(('<', '$', 'os.getenv', 'process.env')):
            return True
    return False


def starts_credential_value(text):
    if not isinstance(text, str) or not text:
        return False
    first_line = text.partition('\n')[0]
    if not first_line.isascii():
        first_line = normalize('NFKC', first_line)
    return bool(VALUE_LINE_SHAPE.match(first_line.lstrip(' \t')))


def contains_credential_pair(previous, current):
    """Check the literal boundary between two messages from one conversation."""
    if not isinstance(previous, str) or not isinstance(current, str):
        return False
    label = previous.rstrip(' \t\r\n').rpartition('\n')[2]
    value = current.partition('\n')[0]
    if not label or not value.strip():
        return False
    adjacent = label + '\n' + value
    if not adjacent.isascii():
        adjacent = normalize('NFKC', adjacent)
    return bool(WRAPPED_AUTH.search(adjacent)) or has_assigned_value(WRAPPED_ASSIGNMENT, adjacent)


def register_credential_checks(db):
    db.create_function('contains_credential', 1, contains_credential, deterministic=True)
    db.create_function('starts_credential_value', 1, starts_credential_value, deterministic=True)
    db.create_function('contains_credential_pair', 2, contains_credential_pair, deterministic=True)


def hermes_credential_ids(db, ids):
    """Find sensitive native messages using their dialogue before the batch boundary."""
    ids = tuple(ids)
    if not ids:
        return set()
    register_credential_checks(db)
    columns = {row[1] for row in db.execute('PRAGMA table_info(messages)')}
    dialogue = ["p.role IN ('user','assistant')", "typeof(p.content)='text'", "length(trim(p.content))>0"]
    if 'display_kind' in columns:
        dialogue.append("(p.display_kind IS NULL OR p.display_kind='steer')")
    if '_compressed_summary' in columns:
        dialogue.append('COALESCE(p._compressed_summary,0)=0')
    predecessor = 'p.content'
    if {'active', 'compacted'} <= columns:
        predecessor = 'CASE WHEN p.active=0 AND p.compacted=0 THEN NULL ELSE p.content END'
    statement = ('SELECT t.id FROM messages t WHERE t.id IN ({}) AND (CASE WHEN contains_credential(t.content) THEN 1 '
                 'WHEN starts_credential_value(t.content) THEN COALESCE((SELECT contains_credential_pair(' + predecessor +
                 ',t.content) FROM messages p '
                 'WHERE p.session_id=t.session_id AND p.id<t.id AND ' + ' AND '.join(dialogue) +
                 ' ORDER BY p.id DESC LIMIT 1),0) ELSE 0 END)')
    found = set()
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        found.update(row[0] for row in db.execute(statement.format(','.join('?' for _ in chunk)), chunk))
    return found


def contains_credential_fields(value):
    """Check structured model data, including assignments split into keys and values."""
    if isinstance(value, dict):
        return any(contains_credential(f'{key}: {item}') if isinstance(item, str)
                   else contains_credential(key) or contains_credential_fields(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(map(contains_credential_fields, value))
    return contains_credential(value)


class CredentialContentError(ValueError):
    """A model-facing payload contains a credential pattern."""
