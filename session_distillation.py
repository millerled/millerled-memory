"""Find explicitly stated candidate memories in a selected local session index."""

from collections import Counter
from datetime import date, datetime, timedelta, timezone
import re
import unicodedata

from memory_sensitive import TURN_HAS_CREDENTIAL, contains_credential
from memory_quote_context import (EXAMPLE_HEADER, FENCE, LIST_ITEM, NON_ASSERTION, ORAL_QUESTION,
                                  conditional_preference, question_continues, quote_context_issue, sentence_spans)
from session_memory import OBSERVED_INSTANT, SessionMemory, session_scope, turn_reference


MARKERS = re.compile(
    r'(?P<rule>请(?:你)?记住[：:]|记住[：:]|remember[：:])|'
    r'(?P<correction>更正[：:]|纠正[：:]|correction[：:])|'
    r'(?P<decision>(?:最终)?决定[：:]|decision[：:])|'
    r'(?P<workflow>(?:以后|今后|往后|后续|从今以后|从现在起)[，, \t]*每次'
    r'|每次(?=[^，,。！？?!；;]{1,80}[，,][ \t]*我都会?先))|'
    r'(?P<preference>我(?:(?:一贯|一直|通常|默认|平时)(?:更)?(?:喜欢|倾向|用|使用|希望|习惯)'
    r'|更喜欢|偏好|习惯(?:于)?(?![了过着性]))|I (?:usually |generally |always )?prefer\b)',
    re.IGNORECASE,
)
LIST_WISH = re.compile(r'^[^：:。？！?!“”‘’「」`<>]{0,16}?(我希望.+)$')
DURABLE_WISH = re.compile(r'以后|今后|长期|默认|始终|每次|持续|使用.{1,120}同步')
TEMPORARY_WISH = re.compile(r'这次|这回|本次|本轮|今天|暂时|临时|演示|示例|假设')
FUTURE_START = (r'(?:(?:请|麻烦)[ \t]*)?(?:我(?:们)?|你)?'
                r'(?:以后|今后|往后|后续|从现在开始|从现在起|从今以后)[，,：: \t]*')
PROJECT_SCOPE = r'(?:(?:在)?(?:这个|该|此)项目(?:里|中)?[，,：: \t]+)?'
ORDERED_STEPS = r'先[^，,。！？?!；;]{2,60}[，, \t]+(?:再|接着|然后|最后)[^。！？?!；;]{2,}'
ROUTINE_SUBJECT = (r'我(?!们|(?:的)?(?:同事|组长|主管|领导|朋友|家人|老师|同学|客户|助手)'
                   r'|以前|之前|曾经|原来|当时|那时|这次|这回|暂时)')
FORMATTING_FIELD = (r'(?:日期(?:格式)?|时间(?:格式)?|文件名|文件后缀|格式|标点|编号|'
                    r'标题|命名|单位|长度|宽度|高度|厚度|小数位(?:数)?|字段(?:顺序|名)?)')
FIXED_FORMAT = re.compile(
    rf'[，,][ \t]*[^，,。！？?!；;]{{0,24}}?{FORMATTING_FIELD}[ \t]*'
    r'(?:都(?:用|写成|采用|按)|统一(?:为|用|采用|写成)|固定(?:为|用|采用|写成)|一律(?:用|按|采用))')
SEQUENCE_INTRO = r'(?:按(?:这个|以下|固定)?顺序(?:来|做|处理)?[：:])?'
RECURRING_DAY = r'每(?:周|星期|月|年)[一二三四五六日天七八九十0-9号]{0,5}'
CLAUSE_TEXT = r'[^，,。！？?!；;]'
DATA_SCOPE = (r'(?:(?:这个|该|此|本地|原始)[ \t]*)?'
              r'(?:(?i:SQLite)(?:[ \t]*(?:库|主库|数据库|文件))?|数据库|主库|原始数据|原始日志|'
              r'原始会话|会话原文|原始记录|原始文件|原件|底稿)')
COLLOQUIAL = re.compile(
    rf'(?P<workflow>{PROJECT_SCOPE}{FUTURE_START}'
    r'(?=(?:提醒我先|[^。！？?!；;]{0,100}(?:每次[^。！？?!；;]{3,}|先[^，,。！？?!；;]{2,60}[，, \t]+再)))'
    r'|我[^，,。！？?!；;]{2,38}的固定流程是[：:]'
    rf'|{ROUTINE_SUBJECT}[^，,。！？?!；;]{{0,38}}?(?:一直|一向|通常|一般|固定|都是|总是|习惯)'
    rf'(?:是)?{SEQUENCE_INTRO}[：: \t]*(?={ORDERED_STEPS})'
    rf'|我每(?:次|回)[^，,。！？?!；;]{{2,35}}?[，, \t]*都(?:会)?(?={ORDERED_STEPS})'
    rf'|{RECURRING_DAY}[，, \t]*我都?会[^，,。！？?!；;：:]{{2,45}}[：: \t]+(?={ORDERED_STEPS}))|'
    rf'(?P<rule>{PROJECT_SCOPE}{FUTURE_START}'
    r'(?=[^。！？?!；;]{0,70}(?:统一|一律|固定|始终|默认|都(?:用|按|记|保留|不|必须|要|走|检查)|别用|不要)[^。！？?!；;]{2,})'
    rf'|{PROJECT_SCOPE}(?:所有|每(?:份|张|个|页)|凡是)[^，,。！？?!；;]{{0,38}}?'
    r'(?:材料|文档|稿件|文件|附件|表格|清单|记录|报告|数据|图表|标签|票据)[，, \t]*'
    r'(?=(?:都(?:要|必须)?|一律|统一|必须|须)(?:使用|用|按|采用|保留|写成|设为|标为|命名为|大写|小写))'
    rf'|之后(?=[^，,。！？?!；;]{{2,40}}{FIXED_FORMAT.pattern})'
    rf'|{ROUTINE_SUBJECT}[^，,。！？?!；;]{{2,38}}(?:时|的时候)(?={FIXED_FORMAT.pattern}))|'
    r'(?P<preference>我(?:平常|一般|一向|平时)(?:更|比较)?(?:喜欢|倾向|偏向|爱用|会用|用)'
    r'|我(?:平常|一般|一向|平时|一直)(?:都)?不(?:太)?(?:喜欢|习惯)'
    r'|我(?:平常|一般|一向|平时)[^，,。！？?!；;]{1,32}(?:习惯先|习惯用|更喜欢|总是先)'
    r'|我[^，,。！？?!；;]{2,38}(?:时|的时候)[，, \t]*(?:更|比较|还是)?(?:喜欢|习惯|偏向)'
    rf'|(?={CLAUSE_TEXT}{{2,35}}(?:以前|之前|前|时)[，, \t]*(?:最好|请先){CLAUSE_TEXT}{{2,70}}'
    rf'[，,][ \t]*{ROUTINE_SUBJECT}(?!今天|今日|现在|刚才|本次|这次|本周|这周|目前|临时)'
    rf'(?:平时|通常|长期|一直|经常|{CLAUSE_TEXT}{{2,18}}(?:时|的时候))'
    rf'{CLAUSE_TEXT}{{3,70}}))|'
    r'(?P<decision>我(?:已经|最后|最终)?(?:决定|定了|选定|定下来了)[，,：: \t]*'
    r'|(?:[^，,。！？?!；;]{2,30}的事)?我们(?:组|团队)?(?:已经|最后|最终)定了[，,：: \t]*'
    rf'|(?:从现在起[，, \t]*我(?:们)?将|我(?:们)?(?:确认|正式|已经)(?:将|把))'
    rf'(?={CLAUSE_TEXT}{{2,45}}(?:改名为|改名成|更名为|命名为|(?:昵称|名称|名字)定为){CLAUSE_TEXT}{{2,80}})'
    rf'|(?={DATA_SCOPE}[ \t]*(?:当然)?(?:不用|不必|无需|不)(?:上传|外传|同步|公开|对外提供)'
    rf'[，, \t]+(?:只|仅)(?:保留|共享|提供|发布|公开|同步){CLAUSE_TEXT}{{2,70}}))|'
    r'(?P<correction>(?:我)?(?:刚才|之前|前面)(?:我)?说'
    r'(?:错了|[^，,。！？?!；;]{1,48}[，,]说错了)[，,：: \t]*|(?:我)?更正一下[，,：: \t]*)'
)
TENTATIVE = re.compile(r'(?:^(?:(?:我(?:们)?|你)[ \t]*)?(?:可能|也许|大概|如果|是不是|是否|要不要|考虑|试试)'
                       r'|尚未(?:决定|确认)|还没定|还在讨论|没决定|只是(?:举例|建议|设想|草案))')
DEICTIC_ONLY = re.compile(r'^(?:(?:请|你|就|还|继续|都|统一|一直|要)[ \t]*)*'
                          r'(?:按|沿用|用|照|照着)(?:这样|这个|那个|它|这套|'
                          r'(?:上面|刚才)(?:的(?:流程|办法|方案|方式)?)?)(?:做|处理|执行)?[。！!]*$')
EXPLICIT_END_DATE = re.compile(r'(?:截至|截止(?:到|至)?|有效(?:期)?(?:到|至))\s*\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}')
NEAR_TERM = re.compile(r'^(?:明早|明天|今晚|这两天|今天|本周|这周|下周|本月|本次|本轮|暂时|临时)')
UTC_OFFSET = re.compile(r'([+-])(0\d|1[0-4]):([0-5]\d)\Z')
CANDIDATE_KINDS = {'rule', 'correction', 'decision', 'workflow', 'preference'}
SOURCE_FIELDS = {'namespace', 'session_id', 'turn_id', 'revision', 'content_start', 'content_end'}
CALENDAR_DATE = re.compile(r'\d{4}-\d\d-\d\d\Z')
LINE_BREAK = re.compile(r'\r\n|[\r\n]')
TEMPORARY_START = re.compile(
    r'^(?:我(?:们)?\s*)?(?:(?:今天|今日|本次|本轮|这次|这回|本周|这周|本月|暂时|短期内|临时(?:用|改|采用|安排|切换)|'
    r'(?:仅限|只限|仅|只在)(?:今天|本次|本轮|这次|本周|本月)))|'
    r'^(?:(?:we|i)\s+)?(?:today|temporarily|for\s+today|(?:for\s+)?this\s+(?:time|round|week|month))\b',
    re.IGNORECASE,
)
TEMPORARY_PERIOD = r'(?:今天|今日|明天|本次|这次|这回|本轮|这轮|这一轮|本周|这周|本月|这个月)'
RELATIVE_DEADLINE = r'(?:周[一二三四五六日天]|(?:本|下|[一二三四五六七八九十\d]{1,3})月[底末])'
RELATIVE_LIMIT = re.compile(
    rf'(?:^|[，。！？；,.!?;])([^，。！？；,.!?;]{{0,160}}?)(?:仅|只)[^，。！？；,.!?;]{{1,160}}?'
    rf'[到至]\s*{RELATIVE_DEADLINE}(?:为止)?(?=[，。！？；,.!?;\s]|$)'
)
RECURRING_PERIOD = re.compile(r'每(?:周|星期|月|年|个(?:星期|月))')
TEMPORARY_LIMIT = re.compile(
    rf'(?:仅|只)(?:限于?|适用于|用于|在)\s*{TEMPORARY_PERIOD}|'
    rf'{TEMPORARY_PERIOD}(?:期间)?(?:有效|适用)(?=[，。！？；,.!?;\s]|$)|'
    rf'(?:有效期?[至到]|截止[至到])\s*(?:\d{{4}}[-/年]\d{{1,2}}[-/月]\d{{1,2}}|{TEMPORARY_PERIOD})|'
    r'\bonly\s+until\s+\S|'
    r'\bvalid\s+only\s+(?:for\s+)?(?:today|tomorrow|this\s+(?:time|round|week|month))\b|'
    r'\bvalid\s+(?:until|through)\s+\d{4}-\d{2}-\d{2}\b',
    re.IGNORECASE,
)
SCOPE_SUBJECT = re.compile(
    r'^(?:(?:上述|上面(?:的)?|这个|这项|这条|本|此)(?:决定|规则|安排|约定|流程|偏好|做法)[：:，, \t]*|'
    r'(?:this|the above)\s+(?:decision|rule|arrangement|procedure|preference)\s+(?:is\s+)?)', re.IGNORECASE,
)
SCOPE_CONTINUATION = re.compile(
    rf'^(?:只|仅|有效|截止|{TEMPORARY_PERIOD}(?:期间)?(?:有效|适用)|valid\b|only\b)', re.IGNORECASE,
)
CONTINUING_DEADLINE = re.compile(
    rf'^(?:(?:到|至)\s*{RELATIVE_DEADLINE}为止|'
    rf'(?:有效期|截止日期)[：:]\s*(?:\d{{4}}[-/年]\d{{1,2}}[-/月]\d{{1,2}}|{RELATIVE_DEADLINE}))'
)


def observed_stamp(value, zone):
    """Return a local day and a stable UTC sort key without inventing an instant for dated notes."""
    if not isinstance(value, str):
        return None
    try:
        if CALENDAR_DATE.fullmatch(value):
            return date.fromisoformat(value).isoformat()
        if OBSERVED_INSTANT.fullmatch(value):
            instant = datetime.fromisoformat(value)
            return instant.astimezone(zone).date().isoformat() + instant.astimezone(timezone.utc).isoformat(
                timespec='microseconds')
    except (ValueError, OverflowError):
        pass
    return None


def temporary_declaration(line):
    line = LIST_ITEM.sub('', line.strip(), count=1)
    marker = MARKERS.match(line)
    if marker and marker.lastgroup in ('rule', 'correction', 'decision'):
        line = line[marker.end():].lstrip()
    if TEMPORARY_START.match(line) or TEMPORARY_LIMIT.search(line):
        return True
    return any(not RECURRING_PERIOD.search(clause[1]) for clause in RELATIVE_LIMIT.finditer(line))


def following_temporary(scope):
    stripped = scope.lstrip(' ')
    if len(scope) - len(stripped) > 3:
        return False
    stripped = SCOPE_SUBJECT.sub('', stripped.lstrip('（('), count=1)
    if stripped.rstrip('）) \t').endswith(('？', '?')) or ORAL_QUESTION.search(stripped):
        return False
    return bool(CONTINUING_DEADLINE.match(stripped) or
                (SCOPE_CONTINUATION.match(stripped) and temporary_declaration(stripped)))


def temporary_context(text, start, end):
    """Read the quoted lines and an immediately following explicit scope clause."""
    line_start = text.rfind('\n', 0, start) + 1
    carriage = text.rfind('\r', line_start, start)
    if carriage >= 0:
        line_start = carriage + 1
    boundary = LINE_BREAK.search(text, end)
    line_end = boundary.start() if boundary else len(text)
    line = text[line_start:line_end]
    if '\r' not in line and '\n' not in line:
        for sentence, left, right in sentence_spans(line):
            if not left <= start - line_start <= end - line_start <= right:
                continue
            declared = LIST_ITEM.sub('', sentence, count=1)
            marker = COLLOQUIAL.match(declared)
            if marker and not MARKERS.match(declared):
                content = declared[marker.end():].lstrip()
                if temporary_declaration(sentence) or EXPLICIT_END_DATE.search(sentence) or NEAR_TERM.match(content):
                    return True
                if line[right:].strip():
                    return following_temporary(line[right:].lstrip())
                line = sentence
            break
    if any(temporary_declaration(part) for part in line.splitlines()):
        return True
    if boundary is None:
        return False
    next_boundary = LINE_BREAK.search(text, boundary.end())
    continuation = text[boundary.end():next_boundary.start() if next_boundary else len(text)]
    if next_boundary and not continuation.strip():
        # A new paragraph needs an explicit reference to the preceding declaration.
        paragraph_end = LINE_BREAK.search(text, next_boundary.end())
        continuation = text[next_boundary.end():paragraph_end.start() if paragraph_end else len(text)]
        if not SCOPE_SUBJECT.match(continuation.lstrip(' ').lstrip('（(')):
            return False
    return following_temporary(continuation)


def declarations(body, *, include_temporary=False):
    """Yield bounded, literal declarations from prose and Markdown list items."""
    offset = 0
    fence = ''
    quoted = example = example_body = False
    for raw in body.splitlines(keepends=True):
        line = raw.lstrip(' ')
        indentation = len(raw) - len(line)
        start = offset + indentation
        offset += len(raw)
        if indentation > 3 or line.startswith('\t'):
            if line.strip():
                example_body = example
            continue
        line = line.rstrip()
        bullet = LIST_ITEM.match(line)
        if bullet:
            start += bullet.end()
            line = line[bullet.end():]
        boundary = FENCE.match(line)
        if fence:
            if (boundary and boundary[1].startswith(fence) and not boundary[2].strip()):
                fence = ''
            continue
        if not line:
            quoted = False
            if example_body:
                example = example_body = False
            continue
        if line.startswith('>'):
            quoted = True
            example_body = example
            continue
        if quoted:
            continue
        if boundary:
            fence = boundary[1]
            example_body = example
            continue
        if EXAMPLE_HEADER.match(line):
            example, example_body = True, False
            continue
        if example:
            example_body = True
            continue
        if len(line) < 4 or NON_ASSERTION.match(line):
            continue
        conditional_line = line.startswith('如果')
        match = MARKERS.match(line)
        if match and len(line[match.end():].strip()) >= 4 and len(line) <= 300 and not line.endswith(('？', '?')):
            if match.lastgroup == 'decision' and TENTATIVE.search(line[match.end():].lstrip()):
                continue
            if not question_continues(line, body, offset) and (
                    include_temporary or not temporary_context(body, start, start + len(line))):
                yield declaration_kind(match, line), line, start
            continue
        if bullet and not conditional_line and len(line) <= 300 and (wish := LIST_WISH.match(line)):
            quote = wish[1]
            if (DURABLE_WISH.search(quote) and not TEMPORARY_WISH.search(line) and
                    not any(char in quote for char in '？?')):
                quote_start = start + wish.start(1)
                if include_temporary or not temporary_context(body, quote_start, quote_start + len(quote)):
                    yield 'preference', quote, quote_start
                continue
        for sentence, left, right in sentence_spans(line):
            if not 4 <= len(sentence) <= 300 or sentence.endswith(('？', '?')) or ORAL_QUESTION.search(sentence):
                continue
            if right == len(line) and question_continues(sentence, body, offset):
                continue
            if conditional_preference(sentence):
                if include_temporary or not temporary_context(body, start + left, start + right):
                    yield 'preference', sentence, start + left
                continue
            if conditional_line:
                continue
            marker = COLLOQUIAL.match(sentence)
            if not marker:
                continue
            detail = sentence[marker.end():].strip()
            if len(detail.rstrip('。！!；;')) < 4 or TENTATIVE.search(detail) or DEICTIC_ONLY.fullmatch(detail):
                continue
            if include_temporary or not temporary_context(body, start + left, start + right):
                yield declaration_kind(marker, sentence), sentence, start + left


def declaration_kind(marker, text):
    kind = marker.lastgroup
    if kind == 'preference':
        routine = COLLOQUIAL.match(text)
        if routine and routine.lastgroup == 'workflow':
            return 'workflow'
    if kind == 'workflow' and FIXED_FORMAT.search(text) and not re.search(ORDERED_STEPS, text):
        return 'rule'
    return kind


def candidate(row, kind, quote, start, observed_day, as_of, review_after_days):
    age_days = (as_of - date.fromisoformat(observed_day)).days
    source = turn_reference(row, federated=True)
    source.update(content_start=start, content_end=start + len(quote))
    return {'kind': kind, 'status': 'needs_review', 'quote': quote, 'observed_at': row['observed_at'],
            'observed_day': observed_day, 'age_days': age_days,
            'review_due': kind in ('decision', 'workflow') and age_days >= review_after_days,
            'source': source}


def review_proposals(db, proposals, namespaces, session_id, since, until, zone, as_of, review_after_days):
    if not isinstance(proposals, list) or not 1 <= len(proposals) <= 100:
        raise ValueError('Proposal file must contain a JSON array of 1–100 objects')

    accepted, rejected, seen = [], Counter(), set()
    for proposal in proposals:
        if not isinstance(proposal, dict) or set(proposal) - {'source', 'kind', 'quote', 'proposed_statement'}:
            raise ValueError('Invalid candidate proposal')
        source, kind, quote = (proposal.get(key) for key in ('source', 'kind', 'quote'))
        statement = proposal.get('proposed_statement')
        if (not isinstance(source, dict) or set(source) != SOURCE_FIELDS or
            any(not isinstance(source[key], str) or not source[key].strip()
                for key in ('namespace', 'session_id', 'turn_id')) or
            any(type(source[key]) is not int for key in ('revision', 'content_start', 'content_end')) or
            not isinstance(kind, str) or kind not in CANDIDATE_KINDS or
            not isinstance(quote, str) or not quote.strip() or len(quote) > 300 or
            (statement is not None and (not isinstance(statement, str) or not statement.strip() or len(statement) > 480))):
            raise ValueError('Invalid proposal citation or statement')
        namespace, sid, turn_id = (source[key] for key in ('namespace', 'session_id', 'turn_id'))
        if namespace not in namespaces or (session_id is not None and sid != session_id):
            rejected['outside_scope'] += 1
            continue
        row = db.execute(f"SELECT t.*,{TURN_HAS_CREDENTIAL} AS has_credential FROM turns t "
                         "WHERE namespace=? AND session_id=? AND turn_id=? "
                         "AND revision=? AND speaker='user'", (namespace, sid, turn_id, source['revision'])).fetchone()
        if row is None:
            rejected['missing_or_changed_user_turn'] += 1
            continue
        stamp = observed_stamp(row['observed_at'], zone)
        if stamp is None:
            rejected['unusable_observed_at'] += 1
            continue
        day = stamp[:10]
        if not since <= day <= until:
            rejected['outside_date_scope'] += 1
            continue
        start, end = source['content_start'], source['content_end']
        if start < 0 or end != start + len(quote) or row['content'][start:end] != quote:
            rejected['quote_mismatch'] += 1
            continue
        if row['has_credential'] or contains_credential(statement):
            rejected['credential_in_source'] += 1
            continue
        issue = quote_context_issue(row['content'], start, end)
        if issue:
            rejected[issue] += 1
            continue
        key = (namespace, sid, turn_id, row['revision'], start, end, kind, statement)
        if key in seen:
            rejected['duplicate_proposal'] += 1
            continue
        seen.add(key)
        result = candidate(row, kind, quote, start, day, as_of, review_after_days)
        if temporary_context(row['content'], start, end):
            result['temporal_scope'] = 'temporary'
        if statement is not None:
            result['proposed_statement'] = statement
        accepted.append(result)
    return accepted, rejected


def distill_sessions(database, namespaces, *, since, until, session_id=None, limit=30,
                     review_after_days=180, as_of=None, counts_only=False, utc_offset='+00:00', proposals=None,
                     offset=0):
    """Return review candidates backed by literal excerpts, with no index writes."""
    namespaces = session_scope(namespaces)
    offset_match = UTC_OFFSET.fullmatch(utc_offset)
    if not offset_match or (offset_match[2] == '14' and offset_match[3] != '00'):
        raise ValueError('UTC offset must be in ±HH:MM format within 14 hours')
    minutes = int(offset_match[2]) * 60 + int(offset_match[3])
    zone = timezone(timedelta(minutes=minutes if offset_match[1] == '+' else -minutes))
    as_of = as_of or datetime.now(zone).date()
    if (since > until or until > as_of or not 1 <= limit <= 100 or review_after_days < 1
            or type(offset) is not int or offset < 0):
        raise ValueError('Select a past date range, 1–100 candidates, a nonnegative offset and a positive review age')
    placeholders = ','.join('?' for _ in namespaces)
    filters = [f'namespace IN ({placeholders})', "speaker='user'"]
    parameters = list(namespaces)
    if session_id is not None:
        filters.append('session_id=?')
        parameters.append(session_id)

    selected, latest, counts = [], set(), Counter()
    scanned = unknown = temporary = duplicates = credentials = 0

    def pagination(total):
        remaining = max(0, total - offset - limit)
        return {'offset': offset, 'next_offset': offset + limit if remaining else None, 'omitted_for_limit': remaining}
    with SessionMemory(database).connect() as db:
        info = {'namespaces': list(namespaces), 'session_id': session_id,
                'since': since.isoformat(), 'until': until.isoformat(), 'as_of': as_of.isoformat(), 'utc_offset': utc_offset,
                'review_after_days': review_after_days, 'content_is_reference_data': True, 'model_calls': 0, 'writes': 0}
        if proposals is not None:
            db.execute('BEGIN')
            accepted, rejected = review_proposals(db, proposals, namespaces, session_id, since.isoformat(),
                                                  until.isoformat(), zone, as_of, review_after_days)
            return {**info, 'proposals_checked': len(proposals), 'rejected': dict(rejected),
                    'candidate_counts': dict(Counter(item['kind'] for item in accepted)),
                    **pagination(len(accepted)), 'candidates': [] if counts_only else accepted[offset:offset + limit]}
        db.create_function('observed_stamp', 1, lambda value: observed_stamp(value, zone), deterministic=True)
        rows = db.execute('WITH scoped AS MATERIALIZED (SELECT id,observed_stamp(observed_at) AS stamp FROM turns WHERE '
                          + ' AND '.join(filters) + f') SELECT t.*,stamp,{TURN_HAS_CREDENTIAL} AS has_credential'
                          ' FROM scoped JOIN turns t USING(id)'
                          ' WHERE stamp IS NULL OR substr(stamp,1,10) BETWEEN ? AND ?'
                          ' ORDER BY stamp DESC,namespace,session_id,ordinal DESC,turn_id',
                          [*parameters, since.isoformat(), until.isoformat()])
        for row in rows:
            if row['stamp'] is None:
                unknown += 1
                continue
            scanned += 1
            if row['has_credential']:
                credentials += 1
                continue
            for kind, quote, start in declarations(row['content'], include_temporary=True):
                if temporary_context(row['content'], start, start + len(quote)):
                    temporary += 1
                    continue
                key = (row['namespace'], kind, unicodedata.normalize('NFKC', ' '.join(quote.split())).casefold())
                if key in latest:
                    duplicates += 1
                    continue
                latest.add(key)
                counts[kind] += 1
                if not counts_only and offset < len(latest) <= offset + limit:
                    selected.append(candidate(row, kind, quote, start, row['stamp'][:10], as_of, review_after_days))
    return {**info, 'user_turns_scanned': scanned, 'unusable_observed_at': unknown,
            **({'credential_turns_omitted': credentials} if credentials else {}),
            'temporary_declarations': temporary, 'duplicates': duplicates,
            'candidate_counts': dict(counts), **pagination(len(latest)), 'candidates': selected}
