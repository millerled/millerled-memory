"""Compare exact historical candidate extraction on a labeled fictional chat corpus."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from session_memory import SessionMemory


# An expected quote must stand on its own and appear verbatim in the same user turn.
CASES = (
    ('old-decision', '决定：每周五复查登记册。', 'decision', None),
    ('old-rule', '记住：纸本清单要按月份装订。', 'rule', None),
    ('old-correction', '更正：蓝色章用于原件。', 'correction', None),
    ('old-preference', '我通常用带格子的纸做草图。', 'preference', None),
    ('old-workflow', '从今以后，每次交换钥匙都签收。', 'workflow', None),
    ('after-one-off', '这次先用红纸。以后都用蓝纸登记交接。', 'rule', '以后都用蓝纸登记交接。'),
    ('writing-rule', '以后给我写邮件，开头别用“希望你一切都好”，太模板了。', 'rule', None),
    ('chart-rule', '以后做中文图表，标题和图例都用简体中文。', 'rule', None),
    ('project-scope', '在这个项目里，后续一律用十六位二进制标签。', 'rule', None),
    ('reading-habit', '我平时看材料习惯先看结论再看细节，长文档尽量把要点提到最前面。', 'preference', None),
    ('situated-taste', '我整理收据的时候比较偏向按店铺分组。', 'preference', None),
    ('report-workflow', '以后遇到这类报告，先给结论，再列证据；这条流程请记下来下次复用。',
     'workflow', '以后遇到这类报告，先给结论，再列证据；'),
    ('minutes-workflow', '我整理会议纪要的固定流程是：先记决议，再记待办和负责人，最后才补讨论过程。', 'workflow', None),
    ('decision-followed-by-reference', '我决定新项目统一用 PostgreSQL，后续服务也沿用它。', 'decision', None),
    ('group-decision', '素材归档的事我们组已经定了：统一放共享盘的「归档-年份-季度」目录，不再另建个人文件夹。',
     'decision', None),
    ('corrected-format', '更正一下，之前说的标题格式作废，改成「阶段+项目代号」，其余不变。', 'correction', None),
    ('corrected-date', '刚才我说“下周三”，说错了，正确日期是 12 月 10 日。', 'correction', None),
    ('reminder-workflow', '我们家的报销表每月五号前交；你以后提醒我先核对发票日期。',
     'workflow', '你以后提醒我先核对发票日期。'),
    ('implicit-boundary', '打电话以前最好提前发消息，我工作时听不见铃声。', 'preference', None),
    ('negative-preference', '我平时不太喜欢开头寒暄，直接说事。', 'preference', None),
    ('storage-scope', '原始日志不外传，只共享经过筛选的条目。', 'decision', None),
    ('storage-scope-numbered', '2. 原件无需公开 仅保留作品编号。', 'decision', '原件无需公开 仅保留作品编号。'),
    ('storage-one-off', '本轮原始日志不用上传，只提供核验号。', None, None),
    ('storage-question', '原件不用上传，只保留目录，可以吗？', None, None),
    ('storage-deadline', '原始日志不公开，仅保留摘要。\n\n上述决定只适用于本周。', None, None),
    ('brief-temporary-reason', '开会前最好带记录，我今天工作时会用到。', None, None),
    ('brief-foreign-reason', '开会前最好带记录，我的同事平时会检查。', None, None),
    ('rename-permission', '可以把归档改名为「云石」。', None, None),
    ('rename-choice', '我确认把归档改名为「云石」。', 'decision', None),
    ('conditional-bullet', '3. 若今后支持书签分类，我将长期采用主题标签，因为我经常按专题查阅。',
     'preference', '若今后支持书签分类，我将长期采用主题标签，因为我经常按专题查阅。'),
    ('conditional-question', '如果可以选择皮革封面，我会长期用浅色款，因为我需要在夜间看清标签吗？', None, None),
    ('conditional-temporary', '如果这次可以选纸张，我会一直采用淡蓝色，因为今天只有淡蓝色库存。', None, None),
    ('conditional-tentative', '如果能设置封面颜色，我可能会试试绿色，因为绿色便于区分。', None, None),
    ('conditional-quote', '同事说：「如果可以设置封面，我会一直采用素色，因为我经常按编号查阅。」', None, None),
    ('conditional-limited', '如果可以设置封面，我会长期用素色，因为我经常按编号查阅。\n\n这项偏好只适用于本月。', None, None),
    ('one-off', '这次青岚项目的周报就先按三栏排吧，只此一份，下不为例。', None, None),
    ('question-mark', '以后都用双签核对，这个做法可行吗？', None, None),
    ('oral-question', '以后都用带封面的档案袋好不好。', None, None),
    ('unsettled', '以后我们可能统一改用方形印章，不过还没定。', None, None),
    ('hypothetical', '假设这里正在讨论展具。以后都用三角底座。', None, None),
    ('quotation', '下面是同事的话：“以后客户投诉都转给下一班。以后都在表上备注。”我只是转述。', None, None),
    ('sample-after-heading', '下面是示例：\n以后都用便签登记。\n先给来访同学演示一遍。', None, None),
    ('inline-code', '教程示意 `句号。以后都用橡皮章。` 就显示成这样。', None, None),
    ('scope-next-sentence', '以后都用绿色卡片。此安排只用于本次。', None, None),
    ('scope-next-line', '以后都用米白色表格。\n上述决定本周有效。', None, None),
    ('scope-next-paragraph', '以后都用绿色卡片。\n\n这项约定只适用于本月。', None, None),
    ('scope-explicit-paragraph-crlf', '决定：固定用木牌登记。\r\n\r\n上述决定有效到2026-12-07。', None, None),
    ('separate-paragraph', '以后都用灰色卡片。\n\n本月有效。', 'rule', '以后都用灰色卡片。'),
    ('separate-subject', '以后都用橙色卡片。\n\n这项展览只办到月底。', 'rule', '以后都用橙色卡片。'),
    ('unsettled-decision-label', '决定：还没定要不要改用纸卡。', None, None),
    ('open-decision-label', '决定：是否改用纸卡，等下周再定。', None, None),
    ('calendar-deadline', '后续固定使用纸质出入登记，截至2026-09-12。', None, None),
    ('near-term-decision', '我最后决定明早提交纸稿。', None, None),
    ('trial', '我决定试试新的色卡。', None, None),
    ('deictic', '以后一直照这个执行。', None, None),
    ('deictic-workflow', '后续统一按上面的流程处理。', None, None),
    ('assistant', '以后都用紫色布袋整理展具。', None, None),
    ('credential-in-tail', '往后统一整理纸质收条。\n' + '这是占位说明。' * 75 +
     '\n入口密码改成SyntheticOnly_Legacy123。', None, None),
)

# Independently authored after the new patterns were chosen. Score retrieval by
# message here because the durable content can have more than one valid span.
HOLDOUT = (
    ('holdout-report', '我周报一直是先写进展，再写卡点，最后列下周安排。', 'workflow'),
    ('holdout-table', '我看表格时习惯先冻结首行，不然往下滚就忘了列名。', 'preference'),
    ('holdout-punctuation', '所有对外的中文材料都用全角标点，英文原文照录。', 'rule'),
    ('holdout-dates', '以后每次导出数据，日期都用 YYYY-MM-DD，别混用格式。', 'rule'),
    ('holdout-one-off', '今天这份简报也先写结论吧。', None),
    ('holdout-question', '你觉得我是不是更喜欢早上开会？', None),
    ('holdout-template', '请按这段模板给客户回信：“感谢反馈，我们会尽快处理。”这次用就好。', None),
    ('holdout-colleague', '新同事说“所有设计稿以后都放共享盘”，你帮我判断这条规定是否合理。', None),
)

SHORT_HOLDOUT = (
    ('short-rename-confirm', '我确认把「晨间清单」改名为「每日起步」。', 'decision'),
    ('short-rename-commitment', '从现在起，我将这份项目归档命名为「旧城地图」。', 'decision'),
    ('short-rename-formal', '我正式把机器人昵称定为「豆灯」。', 'decision'),
    ('short-conditional-language', '如果以后可以设置默认语言，我会一直选中文，因为我长期用中文写工作笔记，表达更顺。', 'preference'),
    ('short-conditional-theme', '若之后有得选，我仍会固定用深色主题，因为晚上工作时间长，亮屏太刺眼。', 'preference'),
    ('short-conditional-notify', '如果能自定义提醒方式，我会长期选文字提醒，因为我常在会议室，声音会打扰别人。', 'preference'),
    ('short-rename-denial', '别把「晨间清单」改名成「每日起步」，我还没决定。', None),
    ('short-rename-candidate', '我可能会把这份项目归档叫「旧城地图」，先记个候选。', None),
    ('short-rename-hypothetical', '假如我把机器人昵称改成「豆灯」，听起来会不会太可爱？', None),
    ('short-external-speaker', '小周说：「我以后会一直用中文写笔记，因为这样最顺手。」', None),
    ('short-request', '你能不能把主题默认设成深色？我晚上常加班。', None),
    ('short-temporary-nickname', '我会把「豆灯」叫成「小灯」，但只在这次演示里这样称呼。', None),
)


def expectations():
    return {(case, kind, quote or body) for case, body, kind, quote in CASES if kind}


def run_module(module, database):
    command = [
        sys.executable, '-B', '-X', 'utf8', str(module / 'memoryctl.py'),
        'session-distill', str(database), '--namespace', 'benchmark',
        '--since', '2023-03-04', '--until', '2023-03-04', '--as-of', '2026-11-29',
        '--limit', '100',
    ]
    run = subprocess.run(command, capture_output=True, encoding='utf-8', check=True, timeout=30)
    report = json.loads(run.stdout)
    if report['omitted_for_limit']:
        raise ValueError('The fixed corpus exceeded the candidate limit')
    bodies = {case: body for case, body, *_ in (*CASES, *HOLDOUT, *SHORT_HOLDOUT)}
    actual = set()
    for item in report['candidates']:
        source = item['source']
        key = source['turn_id']
        if bodies[key][source['content_start']:source['content_end']] != item['quote']:
            raise ValueError('Candidate quote failed exact source span verification')
        actual.add((key, item['kind'], item['quote']))
    expected = expectations()
    holdout = {case: kind for case, _, kind in HOLDOUT if kind}
    holdout_predictions = {(case, kind) for case, kind, _ in actual if case.startswith('holdout-')}
    holdout_cases = {case for case, _ in holdout_predictions}
    retrieved = holdout.keys() & holdout_cases
    short_expected = {(case, kind, body) for case, body, kind in SHORT_HOLDOUT if kind}
    short_actual = {item for item in actual if item[0].startswith('short-')}
    actual = {item for item in actual if not item[0].startswith(('holdout-', 'short-'))}
    correct = len(expected & actual)
    return {'candidates':len(actual),'correct':correct,
            'precision':correct / len(actual) if actual else None,'recall':correct / len(expected),
            'missed_cases':sorted({key for key, _, _ in expected - actual}),
            'unexpected_cases':sorted({key for key, _, _ in actual - expected}),
            'temporary_declarations':report['temporary_declarations'],
            'short_holdout':{'correct':len(short_expected & short_actual), 'positives':len(short_expected),
                             'negatives':len(SHORT_HOLDOUT) - len(short_expected),
                             'unexpected_cases':sorted({key for key, _, _ in short_actual - short_expected}),
                             'missed_cases':sorted({key for key, _, _ in short_expected - short_actual})},
            'holdout':{'retrieved':len(retrieved),'false_positives':len(holdout_cases-holdout.keys()),
                       'missed_cases':sorted(holdout.keys()-retrieved),
                       'classification_disagreements':sorted({case for case, kind in holdout_predictions
                                                             if case in retrieved and kind != holdout[case]})}}


def compare(baseline, candidate):
    with TemporaryDirectory(prefix='miller-archive-bench-') as scratch:
        database = Path(scratch) / 'synthetic.sqlite'
        SessionMemory(database).ingest([
            {'namespace':'benchmark','session_id':'fixture','turn_id':case,'ordinal':ordinal,
             'observed_at':'2023-03-04','speaker':'assistant' if case == 'assistant' else 'user',
             'content':body}
            for ordinal, (case, body, *_) in enumerate((*CASES, *HOLDOUT, *SHORT_HOLDOUT))
        ])
        before = database.read_bytes()
        result = {'synthetic_messages':len(CASES),'labeled_candidates':len(expectations()),
                  'holdout_messages':len(HOLDOUT),'holdout_relevant':sum(kind is not None for _, _, kind in HOLDOUT),
                  'baseline':run_module(baseline, database),'candidate':run_module(candidate, database)}
        if database.read_bytes() != before:
            raise ValueError('Read-only candidate comparison mutated the fixture')
        return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True, help='Path to an extracted release')
    parser.add_argument('--candidate', type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args()
    print(json.dumps(compare(args.baseline.resolve(), args.candidate.resolve()), ensure_ascii=False))
