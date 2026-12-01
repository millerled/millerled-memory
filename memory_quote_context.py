"""Check that a cited archive span is an assertion in its original context."""

import re


LIST_ITEM = re.compile(r'^(?:[-+*][ \t]+|\d{1,9}[.)、）][ \t]*)')
FENCE = re.compile(r'^(`{3,}|~{3,})(.*)$')
EXAMPLE_HEADER = re.compile(
    r'^(?:(?:下面|以下)(?:这段|是)?(?:为|是一段|一个)?[ \t]*)?'
    r'(?:示例|例子|模板|引用|转述)[：:]$|^(?:example|sample|template|quotation):$', re.I)
NON_ASSERTION = re.compile(
    r'^(?:例如|比如|举例|假设|假如|你能不能|能不能|能否|我在引用|我不确定|'
    r'(?:他|她|同事|朋友|别人|助手|模型)(?:刚才)?(?:说|建议|回答)|'
    r'(?:下面|以下)是.{0,12}(?:话|示例|例子|模板|引用)|(?:填写|复制)(?:这份|以下)?模板[：:]|'
    r'(?:hypothetically|suppose|for example)\b)', re.I
)
ORAL_QUESTION = re.compile(r'(?:吗|么|好不好|行不行|可以不|如何)[。！! \t]*$')
CONTINUED_QUESTION = re.compile(r'(?:这样|这么做|这)(?:可以|行|合适|合理|对)吗[？?。]?|'
                                r'(?:可以吗|行吗|合适吗|好不好|你觉得呢|怎么样)[？?。]?')
QUOTES = {'“':'”', '‘':'’', '「':'」', '『':'』', '"':'"', '`':'`', '（':'）', '《':'》'}
INLINE_QUOTE = re.compile(r'“[^”]*”?|‘[^’]*’?|「[^」]*」?|『[^』]*』?|"(?:[^"\\]|\\.)*"?|`[^`]*`?')
ABBREVIATION = re.compile(r'\b(?:e\.g\.|i\.e\.|mr\.|mrs\.|dr\.|vs\.)$', re.I)
CONDITIONAL_PREFERENCE = re.compile(
    r'^(?:如果|若)(?:以后|之后|今后|将来)?(?:可以|能够?|允许|支持|有得选|有选择)'
    r'[^，,。！？?!；;]{0,48}[，, \t]+我(?:仍|还)?(?:会|将)?(?:一直|长期|固定|始终)'
    r'(?:选择?|优先用|用|使用|采用|设为)[^，,。！？?!；;]{2,48}[，, \t]+(?:因为|原因是)'
    r'[^。！？?!；;]{4,120}[。！!]?$'
)
CONDITIONAL_ONE_OFF = re.compile(
    r'今天|今日|明天|今晚|本次|这次|本轮|这轮|本周|这周|暂时|临时|演示|举例|假设|可能|也许|试试|还没定'
)


def conditional_preference(text):
    return bool(CONDITIONAL_PREFERENCE.fullmatch(text) and not CONDITIONAL_ONE_OFF.search(text)
                and not ORAL_QUESTION.search(text))


def sentence_spans(line):
    """Keep punctuation inside quotes and inline code out of sentence boundaries."""
    closings, start, escaped = [], 0, False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
        elif char == '\\':
            escaped = True
        elif closings and char == closings[-1]:
            closings.pop()
        elif char in QUOTES and (not closings or closings[-1] not in ('"', '`')):
            closings.append(QUOTES[char])
        elif not closings and (char in '。！？?!；;' or (
                char == '.' and (index + 1 == len(line) or line[index + 1].isspace())
                and not ABBREVIATION.search(line[max(0, index - 6):index + 1]))):
            fragment = line[start:index + 1]
            if fragment.strip():
                yield fragment.strip(), start + len(fragment) - len(fragment.lstrip()), index + 1
            start = index + 1
    if not closings and (fragment := line[start:]).strip():
        yield fragment.strip(), start + len(fragment) - len(fragment.lstrip()), start + len(fragment.rstrip())


def question_continues(line, text, next_offset):
    if line.rstrip().endswith(('。', '.', '！', '!', '？', '?', '；', ';')):
        return False
    following = text[next_offset:next_offset + 32].splitlines()
    return bool(following and CONTINUED_QUESTION.fullmatch(following[0].strip()))


def quote_context_issue(text, start, end):
    """Return a conservative reason code for clearly non-assertive source contexts."""
    fence = ''
    quoted = example = example_body = False
    offset = 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip('\r\n')
        line_end = offset + len(line)
        selected_left, selected_right = max(0, start - offset), min(len(line), end - offset)
        offset += len(raw)
        selected = line[selected_left:selected_right] if selected_left < selected_right else ''
        content = line.lstrip(' ')
        indentation = len(line) - len(content)
        prefix = indentation
        bullet = LIST_ITEM.match(content)
        if bullet:
            prefix += bullet.end()
            content = content[bullet.end():]
        boundary = FENCE.match(content) if indentation <= 3 else None
        reason = None
        if fence:
            reason = 'code_context'
            if boundary and boundary[1].startswith(fence) and not boundary[2].strip():
                fence = ''
        elif boundary:
            fence = boundary[1]
            example_body = example
            reason = 'code_context'
        elif not content.strip():
            quoted = False
            if example_body:
                example = example_body = False
        elif content.startswith('>') or quoted:
            quoted = True
            example_body = example
            reason = 'quoted_context'
        elif indentation > 3 or content.startswith('\t'):
            example_body = example
            reason = 'code_context'
        elif EXAMPLE_HEADER.fullmatch(content.rstrip()):
            example, example_body = True, False
            reason = 'example_context'
        elif example:
            example_body = True
            reason = 'example_context'
        elif NON_ASSERTION.match(content):
            reason = 'non_assertion_context'
        if selected.strip():
            if reason is not None:
                return reason
            left = selected_left + len(selected) - len(selected.lstrip()) - prefix
            right = selected_left + len(selected.rstrip()) - prefix
            for enclosed in INLINE_QUOTE.finditer(content):
                if enclosed.start() <= left < enclosed.end() and (
                        left > enclosed.start() or not content[enclosed.end():right].strip('。！？?!；;，, \t')):
                    return 'quoted_context'
            for sentence, first, last in sentence_spans(content):
                if first >= right or last <= left:
                    continue
                if (sentence.endswith(('？', '?')) or ORAL_QUESTION.search(sentence)
                        or last == len(content.rstrip()) and question_continues(content, text, offset)):
                    return 'question_context'
                if conditional_preference(sentence):
                    substantive_end = first + len(sentence.rstrip('。！!'))
                    if left > first or right < substantive_end:
                        return 'incomplete_conditional_context'
        if line_end >= end:
            break
    return None
