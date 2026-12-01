"""Check attribution-aware archive review, confirmation, recall and snapshot export."""

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from memory_mcp import add_engine_path
from memory_quote_context import conditional_preference, quote_context_issue
from session_memory import SessionMemory
from smoke_test import call, connect


QUALIFIED = '如果能自定义提醒频道，我会一直选文字通知，因为我常在多人共用的办公室。'
CLIPPED = '我会一直选文字通知，因为我常在多人共用的办公室。'
BLOCKED = (
    ('markdown-quote', '> 资料引用\r\n我默认放入蓝色周转盒。', '我默认放入蓝色周转盒。', 'quoted_context'),
    ('inline-quote', '她在试稿中写道："我默认把目录名称改成短句。"', '我默认把目录名称改成短句。', 'quoted_context'),
    ('template', '下面是一个示例：\n\n我默认保留纸质登记页。\n\n', '我默认保留纸质登记页。', 'example_context'),
    ('hypothetical', '假设一切重来，我默认以后只登记书面回执。', '我默认以后只登记书面回执。', 'non_assertion_context'),
    ('question', '你觉得我默认选择刻字水杯怎么样？', '我默认选择刻字水杯', 'question_context'),
    ('oral-question', '我默认每周换一次纸张好吗。', '我默认每周换一次纸张', 'question_context'),
    ('fenced-code', '示例：\n\n~~~text\n我默认采用双层纸袋。\n~~~\n', '我默认采用双层纸袋。', 'code_context'),
    ('indented-code', '配置示意\r\n    我默认将旧包裹放到东侧。', '我默认将旧包裹放到东侧。', 'code_context'),
    ('english-question', 'Paper is available. Should I always use the box marked yellow?',
     'I always use the box marked yellow', 'question_context'),
    ('wrapped-question', '我默认把仓库索引做成盒式\r\n这样可以吗？',
     '我默认把仓库索引做成盒式', 'question_context'),
    ('conditional-missing-prefix', QUALIFIED, CLIPPED, 'incomplete_conditional_context'),
    ('conditional-missing-reason', QUALIFIED, '如果能自定义提醒频道，我会一直选文字通知',
     'incomplete_conditional_context'),
)
REPORTED = (
    ('own-setting', '我默认把 `ReviewMode` 设为“逐条确认”。',
     '我默认把 `ReviewMode` 设为“逐条确认”。'),
    ('conditional', '当登记页丢失时，我默认从原始底稿补录。', '当登记页丢失时，我默认从原始底稿补录。'),
    ('after-example', '模板：\n\n> 给出模拟标题。\n\n我默认保留纸本交接单。', '我默认保留纸本交接单。'),
    ('separate-question', '我默认采用有页码的目录。你觉得预览需要加标题吗？', '我默认采用有页码的目录。'),
    ('english-statement', 'I keep the original paper label. Should I print a second copy?',
     'I keep the original paper label.'),
    ('conditional-full', QUALIFIED, QUALIFIED),
)


async def smoke(engine, baseline):
    add_engine_path(engine)
    from memory_hub import MemoryHub
    from memory_diagnostics import source_audit

    with TemporaryDirectory(prefix='miller-archive-context-') as temporary:
        root = Path(temporary)
        work = root / 'vault/work'
        work.mkdir(parents=True)
        config = root / 'hub/config.json'
        config.parent.mkdir()
        project, namespace = '出处合成项目', 'history'
        database = root / 'sessions.sqlite'
        config.write_text(json.dumps({'vault':str(work.parent),'hermes_home':str(root),
            'inputs':[{'kind':'work','path':'work','project':project}],
            'archive_sessions':{project:{'database':str(database),'namespaces':[namespace]}}},ensure_ascii=False),
            encoding='utf-8')
        hub = MemoryHub(config, track_references=False)
        store = SessionMemory(database)
        proposal_path = root / 'proposal.json'
        current = Path(__file__).resolve().parent
        cases = list(BLOCKED) + [(*item, None) for item in REPORTED]
        store.ingest([{'namespace':namespace,'session_id':'context','turn_id':key,'ordinal':index,
                       'observed_at':'2026-03-02','speaker':'user','content':body}
                      for index, (key, body, _, _) in enumerate(cases)])

        def cli(module, *args, expected=0):
            runtime = [sys.executable,'-B','-X','utf8',str(module/'memoryctl.py'),
                       '--engine',str(engine if module == current else module/'engine'),'--config',str(config)]
            run = subprocess.run([*runtime, *map(str,args)], encoding='utf-8', capture_output=True, timeout=20)
            assert run.returncode == expected, (args, run.stdout, run.stderr)
            return json.loads(run.stdout)

        def prepare(key, body, quote):
            start = body.index(quote)
            proposal_path.write_text(json.dumps([{'kind':'preference','quote':quote,'source':{
                'namespace':namespace,'session_id':'context','turn_id':key,'revision':1,
                'content_start':start,'content_end':start+len(quote)}}],ensure_ascii=False), encoding='utf-8')
            return start

        approve = ('session-approve',database,'--proposal-file',proposal_path,'--namespace',namespace,
                   '--project',project,'--input-dir',work,'--title','合成设置')
        apply = ('--apply','--confirmation-source','复核合成夹具')
        before = hub.database.read_bytes(), database.read_bytes()
        duplicate = '我通常先检查目录。'
        repeated = f'{duplicate}\n\n“{duplicate}”'
        assert quote_context_issue(repeated,0,len(duplicate)) is None
        assert quote_context_issue(repeated,repeated.rindex(duplicate),len(repeated)-1) == 'quoted_context'
        for key, body, quote, reason in cases:
            start = prepare(key, body, quote)
            assert quote_context_issue(body,start,start+len(quote)) == reason
            checked = cli(current,'session-distill',database,'--namespace',namespace,'--proposal-file',proposal_path,
                          '--since','2026-03-02','--until','2026-03-02')
            if reason:
                assert not checked['candidates'] and checked['rejected'] == {reason:1}
                assert reason in cli(current,*approve,expected=1)['detail']
                assert reason in cli(current,*approve,*apply,expected=1)['detail']
            else:
                assert len(checked['candidates']) == 1
                if conditional_preference(quote):
                    assert 'Subjective' in cli(current,*approve,expected=1)['detail']
                else:
                    assert cli(current,*approve)['status'] == 'preview'
        assert not list(work.iterdir()) and (hub.database.read_bytes(),database.read_bytes()) == before
        extracted = cli(current,'session-distill',database,'--namespace',namespace,
                        '--since','2026-03-02','--until','2026-03-02')
        assert all(item['source']['turn_id'] != 'wrapped-question' for item in extracted['candidates'])

        old_records = {}
        if baseline is not None:
            for key, body, quote, _ in BLOCKED:
                prepare(key,body,quote)
                saved = cli(baseline,*approve,*apply)
                assert saved['status'] == 'approved'
                prior = cli(baseline,'snapshot-export',root/f'{key}-old.json','--project',project,
                            '--record-id',saved['record_id'])
                assert prior['records'] == 1
                old_records[key] = saved

        good_key, good_body, good_quote = REPORTED[0]
        prepare(good_key,good_body,good_quote)
        positive = cli(current,*approve,*apply)
        assert positive['status'] == 'approved'
        prepare('conditional-full', QUALIFIED, QUALIFIED)
        proposed = json.loads(proposal_path.read_text(encoding='utf-8'))
        proposed[0]['proposed_statement'] = CLIPPED
        proposal_path.write_text(json.dumps(proposed, ensure_ascii=False), encoding='utf-8')
        assert 'with its condition' in cli(current,*approve,*apply,expected=1)['detail']
        prepare('conditional-full', QUALIFIED, QUALIFIED)
        assert 'Subjective' in cli(current,*approve,*apply,expected=1)['detail']
        stable = hub.database.read_bytes(), database.read_bytes()
        sources_before = {path: path.read_bytes() for path in work.glob('*.md')}
        async with connect(engine,config) as client:
            packet = await call(client,'recall',project=project,categories=['preference'],confirmed_only=True)
            assert {item['id'] for item in packet['categories']['preference']} == {positive['record_id']}
            for key, _, quote, _ in BLOCKED:
                if key not in old_records:
                    continue
                suppressed = await call(client,'search_sources',project=project,text=quote,search_mode='literal')
                assert not suppressed['references']
                new = cli(current,'snapshot-export',root/f'{key}-new.json','--project',project,
                          '--record-id',old_records[key]['record_id'])
                assert new['records'] == 0
        expected = {'archive_unasserted_context':len(old_records)} if old_records else {}
        assert source_audit(hub)['reasons'] == expected
        assert (hub.database.read_bytes(), database.read_bytes()) == stable
        assert {path: path.read_bytes() for path in work.glob('*.md')} == sources_before
        print(f'PASS: {len(BLOCKED)} blocked contexts, {len(REPORTED)} reporting controls, '
              f'{len(old_records)} legacy approvals excluded from current recall and new snapshots')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    parser.add_argument('--baseline', type=Path, help='Extracted v0.51.0 release for legacy approval reproduction')
    args = parser.parse_args()
    asyncio.run(smoke(args.engine.resolve(), args.baseline.resolve() if args.baseline else None))
