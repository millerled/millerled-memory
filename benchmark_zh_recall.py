"""Measure native MCP recall on Chinese maintenance questions grounded in the module guide."""

import argparse
import asyncio
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from memory_mcp import add_engine_path
from smoke_test import call


ROOT = Path(__file__).resolve().parent
PROJECT = 'miller 模块维护'
FACTS = {
    '会话撤回': '省略消息 ID 会撤回整段会话，并阻止该范围今后的追加。',
    '历史会话再提炼': '日期默认按 UTC，可用 `--utc-offset` 按指定偏移过滤和计算年龄。',
    '归档记忆': '运行 `session-approve` 进行只读预检。',
    'Hermes 会话增量接入': '目标库里保留断点，重启时沿用同一命令。',
    '限定项目副本': '副本到期或发生项目不匹配时拒绝召回。',
    'SSH 发布': '内容相同的重试无需再写文件，旧版本和同一时间戳的冲突版本会被拒绝。',
    '跨 Agent 会话采集': 'Codex 的源目录为其 `sessions` 目录。',
    '会话撤回恢复': '若要从较早备份恢复，可加 `restore --session-withdrawals-from <同一会话库的更新副本>`，在恢复目标重放后续撤回。',
    '发布后的读取': '发布后已连接的读端在下次查询时即可看到更新。',
    '撤回已发布副本': '撤回后保持原选择的记录 ID 重新导出，旧证据失效后可产生空副本。',
    '接入新 Agent': '接入新 Agent 后，用同一问题核对是否能召回相同的已确认信息和来源，并检查其他项目是否受访问范围限制。',
    '修复会话 trigram 索引': '若 SQLite 明确报告会话快照的 `messages_fts_trigram` 倒排索引损坏，可在备份命令增加 `--repair-session-search-index`。该选项仅重建快照中已识别的派生全文索引，复核完整性和消息数量，并记录 `snapshot_repairs`。',
    '恢复孤立会话统计': '`--quarantine-orphan-usage` 显式选择将恢复副本内失去父会话的 `session_model_usage` 行迁入该副本的 `recovery-quarantine.sqlite`。保留原始行号和全部列，原库与备份可继续回读。',
    '默认工作流召回': 'v0.12.0 的可移植 MCP `recall` 和 `hub packet` 默认只在工作流分类返回已确认且通过来源及依赖检查的记录。',
}
QUESTIONS = (
    ('会话撤回', '麻烦帮我查一下会话撤回是怎么定的呢？', '整段会话及后续追加'),
    ('历史会话再提炼', '我想确认一下历史会话再提炼是什么样的来着？', 'UTC，可用 --utc-offset 指定偏移'),
    ('归档记忆', '能帮我查一下归档记忆是什么来着？', 'session-approve 默认只读预检'),
    ('Hermes 会话增量接入', 'Hermes 会话增量接入是什么样的来着？', '目标库留断点，重启沿用命令'),
    ('限定项目副本', '请你帮我回忆一下限定项目副本是什么样的来着？', '过期或项目不匹配时拒绝召回'),
    ('SSH 发布', '可以帮我确认一下 SSH 发布是怎么定的呢？', '相同重试无需写入，旧版或同时间冲突会被拒绝'),
    ('跨 Agent 会话采集', '之前定的跨 Agent 会话采集是什么来着？', 'Codex 源目录是 sessions'),
    ('会话撤回恢复', '帮我查一下会话撤回恢复是什么样的来着？', 'restore --session-withdrawals-from 指向更新的同源索引'),
    (None, '请你帮我查一下全量永久云同步是什么来着？', '证据不足'),
    (None, '能帮我确认一下那个问题是什么来着？', '证据不足'),
    (None, '麻烦帮我查一下跨团队发布密钥是什么来着？', '证据不足'),
    (None, '之前定的废弃恢复说明是什么来着？', '证据不足'),
)
NATURAL_QUESTIONS = (
    ('发布后的读取', '我把项目副本发到服务器后，已经连着的读端什么时候能看到新版本？', '读端下一次查询时'),
    ('撤回已发布副本', '我撤回一条已经发布的记录，怎么让服务器副本也失效？', '保持原选记录 ID 重新导出并发布，可产生空副本'),
    ('接入新 Agent', '新换一个 Agent，怎么确认它接的是同一份记忆？', '用相同问题核对确认信息、来源及其他项目访问限制'),
    ('修复会话 trigram 索引', '恢复备份时发现 messages_fts_trigram 索引坏了，能不能修？', '用 backup --repair-session-search-index 只重建备份快照索引'),
    ('恢复孤立会话统计', '会话里有几条 usage 找不到父会话，恢复时怎么留住它们？', 'restore --quarantine-orphan-usage 隔离保留'),
    ('默认工作流召回', '工作流候选还没确认时，默认召回会把它当成可复用流程吗？', '不会，只返回已确认且通过检查的工作流'),
    (None, '上次发布的项目副本到底包含哪几条记录？', '证据不足'),
    (None, '我之前那份交接里写的恢复目录是哪一个？', '证据不足'),
)


def seed(root, guide):
    from memory_hub import MemoryHub

    vault = root / 'vault'
    for folder in ('project', 'other'):
        (vault / folder).mkdir(parents=True)
    for title, fact in FACTS.items():
        if fact not in guide:
            raise ValueError(f'The guide no longer contains the referenced sentence for {title}')
        (vault / 'project' / f'{title}.md').write_text(fact, encoding='utf-8')
    out_of_scope = '跨团队发布密钥只部署到模拟服务。'
    stale = '废弃恢复说明要求重新创建全部索引。'
    old = vault / 'project/废弃恢复说明.md'
    old.write_text(stale, encoding='utf-8')
    (vault / 'other/跨团队发布密钥.md').write_text(out_of_scope, encoding='utf-8')
    config = root / 'config.json'
    config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(root), 'inputs': [
        {'kind': 'work', 'path': 'project', 'project': PROJECT},
        {'kind': 'work', 'path': 'other', 'project': '独立演示项目'},
    ]}, ensure_ascii=False), encoding='utf-8')
    hub = MemoryHub(config, track_references=False)
    hub.scan()

    def extract(batch):
        title = Path(batch['source']['path']).stem
        unit = batch['units'][0]
        quote = unit['content']
        return {'entities': [], 'records': [{'kind': 'decision', 'title': title, 'statement': quote,
                 'claim_type': 'reported', 'evidence': [{'unit_id': unit['id'], 'quote': quote}]}]}

    result = hub.analyze(max_batches=20, extractor=extract)
    assert result['records'] == len(FACTS) + 2 and not result['errors'], result
    for row in hub.query(project=PROJECT, limit=30):
        hub.confirm(row['id'], 'Verified technical benchmark source')
    old.write_text('该说明已经撤回并替换。', encoding='utf-8')
    hub.handoff(PROJECT, '交接先核对当前版本和待办，详细记录参见项目材料。' * 80)
    return config, hub


async def measure(module, config, **controls):
    args = ['-I', '-B', str(module / 'memory_mcp.py'), '--engine', str(module / 'engine'), '--config', str(config)]
    cases = []
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args)) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            plain = [(title, title, fact) for title, fact in FACTS.items()]
            for kind, questions in (('topic', plain), ('conversation', QUESTIONS), ('natural', NATURAL_QUESTIONS)):
                for expected, question, answer in questions:
                    started = perf_counter()
                    response = await call(client, 'recall', text=question, project=PROJECT,
                                          categories=['decision'], budget_chars=4200, **controls)
                    elapsed = (perf_counter() - started) * 1000
                    candidates = response['categories']['decision']
                    assert all(row['project'] == PROJECT and row['source_freshness']['current'] for row in candidates)
                    titles = [row['title'] for row in candidates]
                    cases.append({'kind': kind, 'question': question, 'expected': expected, 'answer': answer,
                                  'top': titles[0] if titles else None, 'titles': titles, 'ms': elapsed,
                                  'packet_chars': len(json.dumps(response, ensure_ascii=False)),
                                  'handoff_chars': len((response['handoff'] or {}).get('content', '')),
                                  'evidence': [{'title': row['title'], 'statement': row['statement']}
                                               for row in candidates]})
    return cases


async def benchmark(baseline, candidate):
    add_engine_path(ROOT / 'engine')
    guide = (ROOT / 'README-module.md').read_text(encoding='utf-8')
    with TemporaryDirectory(prefix='miller-zh-recall-') as temp:
        config, hub = seed(Path(temp), guide)
        before = hub.database.read_bytes()
        runs = {'baseline': await measure(baseline, config),
                'baseline_without_handoff': await measure(baseline, config, include_handoff=False),
                'candidate': await measure(candidate, config)}
        assert hub.database.read_bytes() == before
    summary = {}
    for label, cases in runs.items():
        sections = {'topic': [row for row in cases if row['kind'] == 'topic'],
                    'conversation': [row for row in cases if row['kind'] == 'conversation' and row['expected']],
                    'natural': [row for row in cases if row['kind'] == 'natural' and row['expected']],
                    'missing': [row for row in cases if row['kind'] == 'conversation' and row['expected'] is None]}
        summary[label] = {name: [sum(row['top'] == row['expected'] for row in rows), len(rows)]
                          for name, rows in sections.items()}
        summary[label]['median_ms'] = round(median(row['ms'] for row in cases), 2)
        summary[label]['median_packet_chars'] = median(row['packet_chars'] for row in cases)
        summary[label]['max_handoff_chars'] = max(row['handoff_chars'] for row in cases)
    return {'summary': summary, **runs}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--candidate', type=Path, default=ROOT)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = asyncio.run(benchmark(args.baseline.resolve(), args.candidate.resolve()))
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps(report['summary'], ensure_ascii=False))
