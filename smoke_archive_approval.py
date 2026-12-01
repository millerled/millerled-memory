"""Exercise verified-quote approval and recall with an isolated vault and session index."""

import argparse
import asyncio
from contextlib import closing
import json
from pathlib import Path
from shutil import copyfile
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from memory_mcp import add_engine_path
from session_app_archive import capture as capture_app, inspect_page, recheck as recheck_app
from session_memory import SessionMemory
from smoke_test import call, connect


async def smoke(engine):
    add_engine_path(engine)
    from memory_hub import MemoryHub

    with TemporaryDirectory(prefix='miller-archive-approval-') as directory:
        root = Path(directory)
        vault = root / 'vault'
        work, other = vault / 'work', vault / 'other'
        for folder in (work, other):
            folder.mkdir(parents=True)
        project, namespace = '历史测试项目', 'historical-codex'
        config = root / 'hub' / 'config.json'
        config.parent.mkdir()
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(root), 'inputs': [
            {'kind': 'work', 'path': 'work', 'project': project},
            {'kind': 'work', 'path': 'other', 'project': '另一个项目'}], 'archive_sessions': {
                project: {'database': '../sessions.sqlite', 'namespaces': [namespace, 'app-archive']},
                '另一个项目': {'database': '../sessions.sqlite', 'namespaces': ['other']}}}, ensure_ascii=False), encoding='utf-8')
        hub = MemoryHub(config, track_references=False)
        database = root / 'sessions.sqlite'
        store = SessionMemory(database)
        quote = '默认使用中文答复。'
        content = 'PRIVATE_SOURCE_CANARY\n' + quote + '\n后续话题'
        turn = {'namespace': namespace, 'session_id': 's1', 'turn_id': 't1', 'ordinal': 1,
                'observed_at': '2026-03-02T11:00:00+08:00', 'speaker': 'user', 'content': content}
        store.ingest([turn])
        offset = content.index(quote)
        source = {'namespace': namespace, 'session_id': 's1', 'turn_id': 't1', 'revision': 1,
                  'content_start': offset, 'content_end': offset + len(quote)}
        file = root / 'proposal.json'
        proposal = {'kind': 'preference', 'quote': quote, 'source': source, 'proposed_statement': quote}
        file.write_text(json.dumps([proposal], ensure_ascii=False), encoding='utf-8')
        cli = [sys.executable, str(Path(__file__).with_name('memoryctl.py')), '--engine', str(engine), '--config', str(config)]
        common = ['session-approve', str(database), '--proposal-file', str(file), '--title', '答复语言']
        scoped = ['--namespace', namespace, '--project', project, '--input-dir', str(work)]
        apply = ['--apply', '--confirmation-source', '合成测试明确批准']

        def run(*args, expected=0):
            result = subprocess.run([*cli, *args], capture_output=True, encoding='utf-8', timeout=15)
            assert result.returncode == expected, (result.returncode, result.stdout, result.stderr)
            return json.loads(result.stdout)

        original = hub.database.read_bytes(), database.read_bytes()
        preview = run(*common, *scoped)
        assert preview['status'] == 'preview' and preview['source']['revision'] == 1
        assert not list(work.iterdir()) and (hub.database.read_bytes(), database.read_bytes()) == original
        failures = (
            (['--namespace', 'other', '--project', project, '--input-dir', str(work)], apply),
            (['--namespace', namespace, '--project', project, '--input-dir', str(other)], apply),
            (['--namespace', namespace, '--project', '另一个项目', '--input-dir', str(other)], apply),
            (scoped, ['--apply']),
        )
        for arguments, action in failures:
            assert run(*common, *arguments, *action, expected=1)['status'] == 'error'
        assert not list(work.iterdir()) and not list(other.iterdir())
        with hub.connect() as index:
            index.execute("CREATE TRIGGER fixture_failure BEFORE INSERT ON records "
                          "BEGIN SELECT RAISE(ABORT,'synthetic failure after file creation'); END")
        assert run(*common, *scoped, *apply, expected=1)['status'] == 'error'
        assert not list(work.iterdir()) and hub.status()['records'] == 0 and hub.status()['sources'] == 0
        with hub.connect() as index:
            index.execute('DROP TRIGGER fixture_failure')

        async with connect(engine, config) as client:
            missing = await call(client, 'recall', project=project, categories=['preference'], confirmed_only=True)
            assert not missing['categories']['preference']
            result = run(*common, *scoped, *apply)
            assert result['status'] == 'approved' and result['record_id'] == preview['record_id']
            document = Path(result['path'])
            assert quote in document.read_text(encoding='utf-8')
            assert 'PRIVATE_SOURCE_CANARY' not in document.read_text(encoding='utf-8')
            assert run(*common, *scoped, *apply)['status'] == 'unchanged'
            found = await call(client, 'recall', project=project, categories=['preference'], confirmed_only=True)
            row = found['categories']['preference'][0]
            assert row['id'] == result['record_id'] and row['statement'] == quote
            assert row['observed_at'] == '2026-03-02' and row['evidence'][0]['quote'] == quote
            raw = await call(client, 'search_sources', project=project, text=quote, search_mode='literal')
            assert quote in str(raw['references'])
            hidden = await call(client, 'recall', project='另一个项目', categories=['preference'], confirmed_only=True)
            assert not hidden['categories']['preference']
            assert hub.scan()['sources_changed'] == 0 and hub.status()['pending_units'] == 0
            projection = root / 'approved.json'
            copied = run('snapshot-export', str(projection), '--project', project, '--record-id', row['id'])
            assert copied['records'] == 1 and 'PRIVATE_SOURCE_CANARY' not in projection.read_text(encoding='utf-8')

            # A previously unsynced predecessor disqualifies the same approved source revision.
            prior = {**turn, 'turn_id': 'preceding', 'ordinal': 0, 'speaker': 'assistant', 'content': 'Password:'}
            store.ingest([prior])
            before_review = database.read_bytes(), hub.database.read_bytes(), document.read_bytes()
            assert run(*common, *scoped, expected=1)['status'] == 'error'
            omitted = await call(client, 'recall', project=project, categories=['preference'], confirmed_only=True)
            assert not omitted['categories']['preference']
            assert not (await call(client, 'search_sources', project=project, text=quote,
                                   search_mode='literal'))['references']
            pair_export = run('snapshot-export', str(root / 'pair.json'), '--project', project, '--record-id', row['id'])
            assert pair_export['records'] == 0 and pair_export['omitted'][row['id']] == 'unverified_source'
            assert (database.read_bytes(), hub.database.read_bytes(), document.read_bytes()) == before_review
            store.ingest([{**prior, 'content': 'Use the printed guide.'}])

            backup, restore = root / 'backup', root / 'restore'
            run('backup', str(backup), '--session-db', str(database))
            receipt = run('restore', str(backup), str(restore))
            assert receipt['status'] == 'ok' and receipt['archive_sessions']['included'] == [project, '另一个项目']
            restored_config = restore / 'memory-hub/config.json'
            binding = json.loads(restored_config.read_text(encoding='utf-8'))['archive_sessions'][project]['database']
            assert (restored_config.parent / binding).resolve() == restore / 'session-memory/sessions.sqlite'
            async with connect(engine, restored_config) as copied_client:
                restored = await call(copied_client, 'recall', project=project, categories=['preference'], confirmed_only=True)
                assert [item['id'] for item in restored['categories']['preference']] == [row['id']]

            partial, isolated = root / 'no-session-backup', root / 'no-session-restore'
            run('backup', str(partial))
            unavailable = run('restore', str(partial), str(isolated), expected=2)
            assert unavailable['archive_sessions']['unavailable'] == [project, '另一个项目']
            assert unavailable['source_quality']['reasons'] == {'archive_source_unavailable': 1}

            # Candidate revisions are revalidated at explicit approval, independently of the immutable approved source.
            formal = hub.database.read_bytes()
            store.ingest([{**turn, 'content': '更正后的会话正文。'}])
            assert run(*common, *scoped, *apply, expected=1)['status'] == 'error'
            stale = await call(client, 'recall', project=project, categories=['preference'], confirmed_only=True)
            assert not stale['categories']['preference']
            stale_snapshot = run('snapshot-export', str(root / 'stale.json'), '--project', project, '--record-id', row['id'])
            assert stale_snapshot['records'] == 0
            stale_sources = await call(client, 'search_sources', project=project, text=quote, search_mode='literal')
            assert not stale_sources['references']
            store.ingest([turn])
            revised = {**proposal, 'source': {**source, 'revision': 3}}
            file.write_text(json.dumps([revised], ensure_ascii=False), encoding='utf-8')
            regenerated = run(*common, *scoped)
            assert regenerated['record_id'] != result['record_id']
            assert hub.database.read_bytes() == formal
            document.write_text('归档源已被改动。', encoding='utf-8')
            withdrawn = await call(client, 'recall', project=project, categories=['preference'], confirmed_only=True)
            assert not withdrawn['categories']['preference'] and hub.database.read_bytes() == formal

            renewed = run(*common, *scoped, *apply)
            note = Path(renewed['path'])
            raw = await call(client, 'search_sources', project=project, text=quote, search_mode='literal')
            assert {item['path'] for item in raw['references']} == {str(note)}
            undo = ['session-withdraw', str(database), '--namespace', namespace, '--session-id', 's1', '--turn-id', 't1']
            before = database.read_bytes(), hub.database.read_bytes(), note.read_bytes()
            assert run(*undo)['turns'] == 1
            assert (database.read_bytes(), hub.database.read_bytes(), note.read_bytes()) == before
            assert run(*undo, '--apply')['status'] == 'withdrawn'
            assert (hub.database.read_bytes(), note.read_bytes()) == before[1:]
            assert run(*undo, '--apply')['status'] == 'unchanged'
            assert store.ingest([turn])['withdrawn'] == 1
            assert run(*common, *scoped, *apply, expected=1)['status'] == 'error'
            for confirmed_only in (True, False):
                after = await call(client, 'recall', project=project, categories=['preference'],
                                   confirmed_only=confirmed_only)
                assert not after['categories']['preference']
            for granularity in ('passage', 'unit'):
                raw = await call(client, 'search_sources', project=project, text=quote, search_mode='literal',
                                 granularity=granularity)
                assert not raw['references'] and raw['meta']['omitted_unverified_archive_sources'] == 1
            empty = run('snapshot-export', str(root / 'withdrawn.json'), '--project', project,
                        '--record-id', renewed['record_id'])
            assert empty['records'] == 0

            app_source = root / 'app-page.json'
            app_quote = '我通常使用中文答复。'
            unrelated = '决定：交接采用双人复核。'
            part = {'type': 'text', 'text': f'PRIVATE_APP_CANARY\n{app_quote}\n{unrelated}'}
            raw_page = {'schemaVersion': 1, 'thread': {'id': 'archived-app-thread', 'kind': 'codex',
                        'hostId': 'local-app', 'cwd': str(root), 'updatedAt': 1746000100},
                        'page': {'hasMore': True}, 'turns': [
                            {'id': 'app-turn', 'startedAt': 1746000000, 'items': [
                                {'type': 'userMessage', 'id': 'app-user-item', 'content': [
                                    {'type': 'image'}, part]},
                                {'type': 'userMessage', 'id': 'incomplete', 'content': [
                                    {'type': 'text', 'text': '记住：表面完整的前段。'},
                                    {'type': 'text', 'text': '记住：截断文字。', 'truncated': True}]},
                                {'type': 'userMessage', 'id': 'fenced-across-parts', 'content': [
                                    {'type': 'text', 'text': '```text'},
                                    {'type': 'text', 'text': '记住：围栏中的例子。\n```'}]},
                                {'type': 'agentMessage', 'id': 'bot-item', 'content': [
                                    {'type': 'text', 'text': '记住：助手内容。'}]}]},
                            {'id': 'undated', 'startedAt': None, 'items': [
                                {'type': 'userMessage', 'id': 'missing-time', 'content': [
                                    {'type': 'text', 'text': '决定：不要保存无日期陈述。'}]}]}]}

            def write_app_page(page):
                app_source.write_text(json.dumps(page, ensure_ascii=False), encoding='utf-8')

            write_app_page(raw_page)
            app = ['session-app-archive', str(app_source), '--project-root', str(root)]
            capture = ['--database', str(database), '--namespace', 'app-archive', '--project', project]
            recheck = ['--recheck', *capture]
            before = database.read_bytes(), hub.database.read_bytes()
            summary = run(*app, '--counts-only')
            assert summary == {'status': 'preview', 'turns': 2, 'has_more': True, 'user_items': 4,
                               'source_version_available': True,
                               'unknown_time': 1, 'unavailable_text_parts': 1, 'candidate_count': 2}
            first, old = run(*app)['candidates']
            assert first['quote'] == app_quote and first['source']['part'] == 1
            assert old['quote'] == unrelated and old['review_due']
            scoped_body = '记住：二维码放在门口，仅用于本次。\n我习惯先检查门口照明。'
            scoped_turn = {**raw_page['turns'][0], 'items': [{'type': 'userMessage', 'id': 'timed-scope',
                           'content': [{'type': 'text', 'text': scoped_body}]}]}
            scoped_report = inspect_page({**raw_page, 'turns': [scoped_turn]}, root).report
            assert scoped_report['temporary_declarations'] == 1
            assert [item['quote'] for item in scoped_report['candidates']] == ['我习惯先检查门口照明。']
            source_range = scoped_report['candidates'][0]['source']
            assert scoped_body[source_range['content_start']:source_range['content_end']] == '我习惯先检查门口照明。'
            sensitive_text = '决定：挂牌统一编号。\n门口密码改成\nSyntheticOnly_Beta48。'
            sensitive_turn = {**scoped_turn, 'items': [{'type': 'userMessage', 'id': 'credential-scope',
                              'content': [{'type': 'text', 'text': sensitive_text}]}]}
            sensitive_report = inspect_page({**raw_page, 'turns': [sensitive_turn]}, root).report
            assert sensitive_report['credential_items_omitted'] == 1 and not sensitive_report['candidates']
            assert run(*app, '--project-root', str(other), expected=1)['status'] == 'error'
            assert run(*app, '--capture', first['selection'], *capture, '--project', '另一个项目',
                       expected=1)['status'] == 'error'
            assert (database.read_bytes(), hub.database.read_bytes()) == before

            common_index = root / 'before-branch.sqlite'
            copyfile(database, common_index)

            stage = run(*app, '--capture', first['selection'], *capture)
            assert stage['changes']['added'] == 1 and stage['app_source'] == first['source']
            assert run(*app, '--capture', first['selection'], *capture)['changes']['unchanged'] == 1
            rows = store.turns('app-archive')
            assert len(rows) == 1 and rows[0]['content'] == app_quote
            assert hub.database.read_bytes() == before[1]
            write_app_page({**raw_page, 'thread': {**raw_page['thread'], 'hostId': 'different-host'}})
            other_host = run(*app)['candidates'][0]
            assert run(*app, '--capture', other_host['selection'], *capture, expected=1)['status'] == 'error'
            assert store.turns('app-archive') == rows
            write_app_page(raw_page)
            file.write_text(json.dumps(stage['proposals'], ensure_ascii=False), encoding='utf-8')
            app_approval = ['--namespace', 'app-archive', '--project', project, '--input-dir', str(work)]
            assert run(*common, *app_approval)['status'] == 'preview'
            confirmed = run(*common, *app_approval, *apply)
            retained = await call(client, 'recall', project=project, categories=['preference'], confirmed_only=True)
            assert [item['id'] for item in retained['categories']['preference']] == [confirmed['record_id']]
            assert run(*app, '--capture', old['selection'], *capture)['changes']['added'] == 1
            app_backup = root / 'before-app-recheck'
            run('backup', str(app_backup), '--session-db', str(database))
            original_page = json.loads(app_source.read_text(encoding='utf-8'))
            original_db = database.read_bytes()
            write_app_page({**original_page, 'turns': []})
            assert run(*app, '--counts-only')['candidate_count'] == 0
            assert run(*app, *recheck, '--apply')['counts'] == {'not_observed': 2}
            assert store.turns('app-archive')[0]['content'] == app_quote
            assert database.read_bytes() == original_db
            clipped = json.loads(json.dumps(original_page))
            clipped['thread']['updatedAt'] += 1
            clipped['turns'][0]['items'][0]['content'][1]['truncated'] = True
            write_app_page(clipped)
            assert run(*app, *recheck, '--apply')['counts'] == {'not_observed': 2}
            assert database.read_bytes() == original_db

            part['text'] = part['text'].replace(app_quote, '我通常使用英文答复。')
            write_app_page(raw_page)
            collision = run(*app)['candidates'][0]
            preview = run(*app, *recheck)
            assert preview['counts'] == {'version_conflict': 2} and preview['quotes_to_suspend'] == 1
            assert run(*app, '--capture', collision['selection'], *capture, expected=1)['status'] == 'version_conflict'
            assert database.read_bytes() == original_db

            old_app = inspect_page(original_page, root)
            same_time_app = inspect_page(raw_page, root)
            capture_copy = root / 'capture-copy.sqlite'
            copyfile(database, capture_copy)
            later_app = inspect_page({**raw_page, 'thread': {**raw_page['thread'],
                                     'updatedAt': raw_page['thread']['updatedAt'] + 1}}, root)
            unchanged = later_app.report['candidates'][1]
            result = capture_app(capture_copy, 'app-archive', later_app, unchanged)
            assert result['quotes_suspended'] == 1 and result['changes']['unchanged'] == 1
            assert [r['content'] for r in SessionMemory(capture_copy).turns('app-archive')] == [unrelated]
            # Merely inspecting or capturing the unchanged quote must not materialize an unselected quote.
            assert capture_app(capture_copy, 'app-archive', later_app, unchanged)['quotes_suspended'] == 0

            recheck_copy = root / 'recheck-copy.sqlite'
            copyfile(database, recheck_copy)
            result = recheck_app(recheck_copy, 'app-archive', same_time_app, apply=True)
            assert result['quotes_suspended'] == 1 and result['counts'] == {'version_conflict': 2}
            assert [r['content'] for r in SessionMemory(recheck_copy).turns('app-archive')] == [unrelated]
            for page in (old_app, same_time_app):
                result = capture_app(recheck_copy, 'app-archive', page, page.report['candidates'][0])
                assert result['status'] == 'version_conflict'

            fork_index = root / 'same-second-fork.sqlite'
            copyfile(common_index, fork_index)
            for candidate in same_time_app.report['candidates']:
                assert capture_app(fork_index, 'app-archive', same_time_app, candidate)['status'] == 'captured'
            fork_restore = root / 'same-second-restore'
            result = run('restore', str(app_backup), str(fork_restore), '--session-withdrawals-from', str(fork_index),
                         expected=2)
            conflict_receipt = {'versions_updated': 1, 'quotes_suspended': 1, 'version_conflicts': 1}
            assert result['session_archive_recheck'] == conflict_receipt
            assert 'archive_source_version_conflict' in result['issues']
            restored_session = fork_restore / 'session-memory/sessions.sqlite'
            restored_config = fork_restore / 'memory-hub/config.json'
            result = SessionMemory(restored_session).context('app-archive', '双人', strategy='session')
            assert unrelated in result['context'] and app_quote not in result['context']
            result = run('--config', str(restored_config), 'snapshot-export', str(root / 'conflict-export.json'),
                         '--project', project, '--record-id', confirmed['record_id'])
            assert result['records'] == 0
            # Restoring from a replica carrying a known conflict keeps the original behind the barrier.
            second_restore = root / 'conflict-relayed'
            result = run('restore', str(app_backup), str(second_restore), '--session-withdrawals-from',
                         str(restored_session), expected=2)
            assert result['session_archive_recheck'] == conflict_receipt
            async with connect(engine, restored_config) as restored_client:
                packet = await call(restored_client, 'recall', project=project, categories=['preference'],
                                    confirmed_only=True)
                assert not packet['categories']['preference']
                raw = await call(restored_client, 'search_sources', project=project, text=app_quote, search_mode='literal')
                assert not raw['references']
                for page in (old_app, same_time_app):
                    assert capture_app(restored_session, 'app-archive', page,
                                       page.report['candidates'][0])['status'] == 'version_conflict'
                result = capture_app(restored_session, 'app-archive', later_app, later_app.report['candidates'][0])
                assert result['proposals'][0]['source']['revision'] == 3
                packet = await call(restored_client, 'recall', project=project, categories=['preference'],
                                    confirmed_only=True)
                assert not packet['categories']['preference']

            # A later fork may not have captured the changed slot at all.
            later_index = root / 'later-fork.sqlite'
            copyfile(common_index, later_index)
            assert capture_app(later_index, 'app-archive', later_app, unchanged)['status'] == 'captured'
            later_restore = root / 'later-restore'
            result = run('restore', str(app_backup), str(later_restore), '--session-withdrawals-from',
                         str(later_index), expected=2)
            assert result['session_archive_recheck'] == {**conflict_receipt, 'version_conflicts': 0}
            rows = SessionMemory(later_restore / 'session-memory/sessions.sqlite').turns('app-archive')
            assert [r['content'] for r in rows] == [unrelated]

            part['text'] = part['text'].replace('我通常使用英文答复。', '这次我们用英文答复。')
            raw_page['thread']['updatedAt'] += 1
            write_app_page(raw_page)
            preview = run(*app, *recheck)
            assert preview['counts'] == {'would_suspend': 1, 'unchanged': 1}
            assert database.read_bytes() == original_db
            assert run(*app, *recheck, '--apply')['counts'] == {'changed': 1, 'unchanged': 1}
            rows = store.turns('app-archive')
            assert len(rows) == 1 and rows[0]['content'] == unrelated
            session = store.context('app-archive', '交接', strategy='session')
            assert app_quote not in session['context'] and 'archive-source-changed' not in session['context']
            changed_db = database.read_bytes()
            assert run(*app, *recheck, '--apply')['counts'] == {'unchanged': 1}
            assert database.read_bytes() == changed_db
            stale = await call(client, 'recall', project=project, categories=['preference'], confirmed_only=True)
            assert not stale['categories']['preference']
            assert run(*common, *app_approval, *apply, expected=1)['status'] == 'error'

            write_app_page(original_page)
            assert run(*app, *recheck, '--apply')['counts'] == {'older_page': 1}
            assert run(*app, '--capture', first['selection'], *capture, expected=1)['status'] == 'older_page'
            assert database.read_bytes() == changed_db
            part['text'] = part['text'].replace('这次我们用英文答复。', '我通常使用英文答复。')
            raw_page['thread']['updatedAt'] += 1
            write_app_page(raw_page)
            new = run(*app)['candidates'][0]
            revision = run(*app, '--capture', new['selection'], *capture)
            assert revision['changes']['updated'] == 1 and revision['proposals'][0]['source']['revision'] == 3
            stale = await call(client, 'recall', project=project, categories=['preference'], confirmed_only=True)
            assert not stale['categories']['preference']
            assert run(*common, *app_approval, *apply, expected=1)['status'] == 'error'
            restored = root / 'restored-app-recheck'
            status = run('restore', str(app_backup), str(restored), '--session-withdrawals-from', str(database),
                         expected=2)
            assert status['session_reconciliation_basis'] == 'session_index_identity'
            assert status['knowledge']['unverified_records'] == status['source_quality']['counts']['stale_records']
            assert status['session_archive_recheck'] == {'versions_updated': 1, 'quotes_suspended': 1,
                                                          'version_conflicts': 0}
            restored_db = restored / 'session-memory/sessions.sqlite'
            assert [row['content'] for row in SessionMemory(restored_db).turns('app-archive')] == [unrelated]
            async with connect(engine, restored / 'memory-hub/config.json') as copied_client:
                restored_facts = await call(copied_client, 'recall', project=project, categories=['preference'],
                                            confirmed_only=True)
                assert not restored_facts['categories']['preference']
            ref = revision['proposals'][0]['source']
            args = ['session-withdraw', str(database), '--namespace', 'app-archive',
                    '--session-id', ref['session_id'], '--turn-id', ref['turn_id']]
            assert run(*args, '--apply')['status'] == 'withdrawn'
            assert run(*app, '--capture', new['selection'], *capture)['status'] == 'withdrawn'
            with store.connect() as index:
                assert index.execute('PRAGMA user_version').fetchone()[0] == 4

            brief = '决定：使用琥珀色审查单。\r\n\r\n上述决定有效至2026-03-05。'
            quote_without_scope = '使用琥珀色审查单'
            position = brief.index(quote_without_scope)
            store.ingest([{**turn, 'turn_id': 'dated-temporary', 'content': brief}])
            scoped_proposal = {'kind': 'decision', 'quote': quote_without_scope,
                               'source': {**source, 'turn_id': 'dated-temporary', 'revision': 1,
                                          'content_start': position, 'content_end': position + len(quote_without_scope)}}
            file.write_text(json.dumps([scoped_proposal], ensure_ascii=False), encoding='utf-8')
            assert '--valid-to' in run(*common, *scoped, expected=1)['detail']
            assert run(*common, *scoped, '--valid-to', '2026-03-02', expected=1)['status'] == 'error'
            options = (*common, *scoped, '--valid-to', '2026-03-05')
            receipt = run(*options, *apply)
            assert receipt['status'] == 'approved' and receipt['valid_to'] == '2026-03-05T00:00:00+08:00'
            assert run(*options, *apply)['status'] == 'unchanged'
            assert run(*common, *scoped, '--valid-to', '2026-03-06', *apply, expected=1)['status'] == 'error'
            current = await call(client, 'recall', project=project, text='琥珀色', categories=['decision'],
                                 confirmed_only=True)
            assert not current['categories']['decision']
            past = await call(client, 'recall', project=project, text='琥珀色', categories=['decision'],
                              effective_at='2026-03-04')
            assert [item['id'] for item in past['categories']['decision']] == [receipt['record_id']]
            past_cutoff = await call(client, 'recall', project=project, text='琥珀色', categories=['decision'],
                                     effective_at='2026-03-05')
            assert not past_cutoff['categories']['decision']

            boundary_quote = '决定：晚班统一使用靛蓝色通行证。'
            deadline = {'type': 'text', 'text': '这项安排本周有效。'}
            user_item = {'type': 'userMessage', 'id': 'badge-message',
                         'content': [{'type': 'text', 'text': boundary_quote}]}
            original = {**raw_page, 'thread': {**raw_page['thread'], 'id': 'scope-thread', 'updatedAt': 1746000100},
                        'turns': [{'id': 'badge-turn', 'startedAt': 1746000000, 'items': [user_item]}]}
            write_app_page(original)
            selection = run(*app)['candidates'][0]['selection']
            staged = run(*app, '--capture', selection, *capture)
            file.write_text(json.dumps(staged['proposals'], ensure_ascii=False), encoding='utf-8')
            confirmed = run(*common, *app_approval, *apply)

            async def badge_records():
                report = await call(client, 'recall', project=project, text='靛蓝色通行证', categories=['decision'],
                                    confirmed_only=True)
                return [row['id'] for row in report['categories']['decision']]

            assert await badge_records() == [confirmed['record_id']]
            separate = {**original['turns'][0], 'items': [user_item,
                        {'type': 'userMessage', 'id': 'separate-message', 'content': [deadline]}]}
            assert inspect_page({**original, 'turns': [separate]}, root).report['candidate_count'] == 1
            with_image = {**original['turns'][0], 'items': [
                {**user_item, 'content': [*user_item['content'], {'type': 'image'}, deadline]}]}
            assert inspect_page({**original, 'turns': [with_image]}, root).report['candidate_count'] == 1
            with_newline = {**original['turns'][0], 'items': [
                {**user_item, 'content': [{'type': 'text', 'text': boundary_quote + '\r\n'}, deadline]}]}
            assert inspect_page({**original, 'turns': [with_newline]}, root).report['temporary_declarations'] == 1
            in_scope = {**original['turns'][0], 'items': [{**user_item, 'content': [*user_item['content'], deadline]}]}
            revised = {**original, 'thread': {**original['thread'], 'updatedAt': 1746000101}, 'turns': [in_scope]}
            write_app_page(revised)
            report = run(*app)
            assert report['temporary_declarations'] == 1 and not report['candidates']
            before = database.read_bytes(), hub.database.read_bytes()
            assert run(*app, *recheck)['counts'] == {'would_suspend': 1}
            assert (database.read_bytes(), hub.database.read_bytes()) == before
            assert run(*app, *recheck, '--apply')['quotes_suspended'] == 1
            assert not await badge_records()
            assert Path(confirmed['path']).is_file()
            hidden_snapshot = run('snapshot-export', str(root / 'scoped-badge.json'), '--project', project,
                                  '--record-id', confirmed['record_id'])
            assert hidden_snapshot['records'] == 0
            assert run(*common, *app_approval, expected=1)['status'] == 'error'
            write_app_page(original)
            assert run(*app, '--capture', selection, *capture, expected=1)['status'] == 'older_page'
            assert not await badge_records()
    print('PASS: approval, app archive capture, versioned recheck, withdrawal, replay barrier, MCP and snapshots')


async def smoke_native_approval(engine):
    add_engine_path(engine)
    from memory_hub import MemoryHub

    with TemporaryDirectory(prefix='miller-harvest-approval-') as directory:
        root = Path(directory)
        work, archive = root / 'vault/work', root / 'vault/harvest'
        for folder in (work, archive):
            folder.mkdir(parents=True)
        native, database = root / 'state.db', root / 'sessions.sqlite'
        config = root / 'hub/config.json'
        config.parent.mkdir()
        project, namespace = '历史审批隔离项目', 'native-project'
        config.write_text(json.dumps({'vault': str(work.parent), 'hermes_home': str(root),
            'harvest_output': 'harvest', 'inputs': [{'kind': 'work', 'path': 'work', 'project': project}],
            'archive_sessions': {project: {'database': '../sessions.sqlite', 'namespaces': [namespace, 'manual']}}},
            ensure_ascii=False), encoding='utf-8')
        hub = MemoryHub(config, track_references=False)
        decision = '决定：本项目交接清单放入固定的纸质登记册。'
        body = decision + '\n用于测试的简短背景。'
        ts = 1730000000
        with closing(sqlite3.connect(native)) as db, db:
            db.executescript('''
                CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,hidden INTEGER,parent_session_id TEXT);
                INSERT INTO sessions VALUES ('fixture','desktop',0,NULL);
                CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT,session_id TEXT,role TEXT,timestamp REAL,
                    content TEXT,display_kind TEXT,_compressed_summary INTEGER DEFAULT 0,
                    active INTEGER DEFAULT 1,compacted INTEGER DEFAULT 0);
            ''')
            db.executemany("INSERT INTO messages(session_id,role,timestamp,content) VALUES ('fixture',?,?,?)", [
                ('assistant',ts,'前置上下文。'), ('user',ts+1,body),
                ('user',ts+2,'以后每次清点材料都先核对批次号。'), ('assistant',ts+3,'收尾锚点。')])
        note = archive / '原始记录.md'
        note.write_text('<!-- hermes-harvest:fixture:0:0 -->\n\n> [!note] 自动沉淀\n\n'
                        '来源：Hermes 对话 `fixture`；消息 4；记录于 2025-01-01T00:00:00+00:00。\n',
                        encoding='utf-8')
        cli = [sys.executable, '-B', str(Path(__file__).with_name('memoryctl.py')), '--engine', str(engine),
               '--config', str(config)]

        def run(*arguments, expected=0):
            result = subprocess.run([*cli, *map(str, arguments)], capture_output=True, encoding='utf-8', timeout=15)
            assert result.returncode == expected, (result.stdout, result.stderr)
            return json.loads(result.stdout)

        sync = ['session-sync-hermes', database, '--source', native, '--namespace', namespace, '--session-id', 'fixture']
        assert run(*sync)['added'] == 4
        store = SessionMemory(database)
        turn = next(row for row in store.turns(namespace) if row['turn_id'] == '2')
        store.ingest([{**turn, 'namespace': 'manual'}])

        def selection(kind):
            indexed = run('harvest-audit', '--note', note.name, '--expand-cited-sessions', '--review-index')
            return next(row['selection'] for row in indexed['review_index']['candidates'] if row['kind'] == kind)

        token = selection('decision')
        options = ['session-approve', database, '--project', project, '--title', '纸质交接册',
                   '--input-dir', work, '--harvest-note', note.name, '--expand-cited-sessions']
        approve = [*options, '--namespace', namespace, '--harvest-selection', token]
        native_before, index_before, hub_before = native.read_bytes(), database.read_bytes(), hub.database.read_bytes()
        preview = run(*approve)
        assert preview['status'] == 'preview' and preview['statement'] == decision
        assert preview['source']['native_source'] == 'hermes' and preview['source']['revision'] == 1
        assert preview['source']['turn_id'] == '2' and preview['source']['observed_at'] == turn['observed_at']
        assert not list(work.iterdir()) and (native.read_bytes(),database.read_bytes(),hub.database.read_bytes()) == (
            native_before,index_before,hub_before)
        assert run(*options, '--namespace', 'manual', '--harvest-selection', token, expected=1)['error_type'] == (
            'CandidateSelectionUnavailable')
        assert 'workflows require confirmed working evidence' in run(*options, '--namespace', namespace,
            '--harvest-selection', selection('workflow'), expected=1)['detail']

        changed_body = body.replace('简短', '调整')
        assert len(changed_body) == len(body)
        with closing(sqlite3.connect(native)) as db, db:
            db.execute('UPDATE messages SET content=? WHERE id=2', (changed_body,))
        assert run(*approve, '--apply', '--confirmation-source', '合成确认', expected=1)['error_type'] == (
            'CandidateSelectionUnavailable')
        assert run(*options, '--namespace', namespace, '--harvest-selection', selection('decision'),
                   expected=1)['error_type'] == 'CandidateSelectionUnavailable'
        assert not list(work.iterdir())
        with closing(sqlite3.connect(native)) as db, db:
            db.execute('UPDATE messages SET content=? WHERE id=2', (body,))
        applied = run(*approve, '--apply', '--confirmation-source', '合成确认')
        assert applied['status'] == 'approved' and applied['record_id'] == preview['record_id']
        assert run(*approve, '--apply', '--confirmation-source', '合成确认')['status'] == 'unchanged'
        receipt = Path(applied['path'])
        proof = receipt.read_bytes()
        assert not str(native).encode() in proof
        row_id = applied['record_id']
        manual = root / 'same-citation.json'
        manual.write_text(json.dumps([{'kind': 'decision', 'quote': decision, 'source': {
            key: applied['source'][key] for key in ('namespace','session_id','turn_id','revision',
                                                    'content_start','content_end')}}], ensure_ascii=False),
            encoding='utf-8')
        assert run('session-approve', database, '--proposal-file', manual, '--project', project,
                   '--title', '纸质交接册', '--input-dir', work, '--namespace', namespace, expected=1)['status'] == 'error'
        assert list(work.iterdir()) == [receipt]
        backup = root / 'backup'
        run('backup', backup, '--session-db', database)
        restored = run('restore', backup, root / 'restore')
        assert restored['status'] == 'ok' and restored['archive_sessions']['included'] == [project]

        async with connect(engine, config) as client:
            async def visible():
                response = await call(client, 'recall', project=project, categories=['decision'], confirmed_only=True)
                return [row['id'] for row in response['categories']['decision']]

            assert await visible() == [row_id]
            with closing(sqlite3.connect(native)) as db, db:
                db.execute('UPDATE messages SET active=0,compacted=1 WHERE id=2')
            assert await visible() == [row_id]
            with closing(sqlite3.connect(native)) as db, db:
                db.execute("UPDATE sessions SET hidden=1 WHERE id='fixture'")
            assert not await visible()
            assert not (await call(client, 'search_sources', project=project, text=decision,
                                   search_mode='literal'))['references']
            projection = run('snapshot-export', root / 'hidden.json', '--project', project, '--record-id', row_id)
            assert projection['records'] == 0 and projection['omitted'][row_id] == 'unverified_source'
            with closing(sqlite3.connect(native)) as db, db:
                db.execute("UPDATE sessions SET hidden=0 WHERE id='fixture'")
                db.execute('UPDATE messages SET content=? WHERE id=2', (changed_body,))
            assert not await visible()
            with closing(sqlite3.connect(native)) as db, db:
                db.execute('UPDATE messages SET content=? WHERE id=2', (body,))
            assert await visible() == [row_id]
            original = native.with_name('retained-original.db')
            native.rename(original)
            copyfile(original, native)
            assert not await visible()
            assert run(*approve, expected=1)['error_type'] == 'CandidateSelectionUnavailable'
            degraded = run('restore', backup, root / 'restore-with-replaced-native', expected=2)
            assert degraded['source_quality']['reasons'] == {'archive_native_source_changed': 1}
            assert receipt.read_bytes() == proof and database.read_bytes() == index_before
    print('PASS: native archive approval, stale selection, index binding, hidden or replaced source and export')


def smoke_approval_review(engine):
    add_engine_path(engine)
    from memory_hub import MemoryHub
    from session_approval import approve_session

    with TemporaryDirectory(prefix='miller-archive-review-') as directory:
        root = Path(directory)
        vault = root / 'vault'
        work, other = vault / 'work', vault / 'other'
        work.mkdir(parents=True)
        other.mkdir()
        database = root / 'sessions.sqlite'
        config = root / 'config.json'
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(root), 'inputs': [
            {'kind': 'work', 'path': 'work', 'project': 'Pine'},
            {'kind': 'work', 'path': 'other', 'project': 'Oak'}], 'archive_sessions': {
                'Pine': {'database': str(database), 'namespaces': ['pine']},
                'Oak': {'database': str(database), 'namespaces': ['oak']}}}), encoding='utf-8')
        hub = MemoryHub(config, track_references=False)
        store = SessionMemory(database)

        def review(turn_id, observed_at, statement, *, namespace='pine', title='Export Format', **options):
            store.ingest([{'namespace': namespace, 'session_id': turn_id, 'turn_id': turn_id, 'ordinal': 1,
                           'speaker': 'user', 'observed_at': observed_at, 'content': statement}])
            source = {'namespace': namespace, 'session_id': turn_id, 'turn_id': turn_id, 'revision': 1,
                      'content_start': 0, 'content_end': len(statement)}
            project, target = ('Pine', work) if namespace == 'pine' else ('Oak', other)
            return approve_session(hub, database, [{'kind': 'decision', 'quote': statement, 'source': source}],
                                   namespace=namespace, project=project, input_dir=target, title=title, **options)

        confirmation = {'apply': True, 'confirmation_source': 'Synthetic review fixture'}
        old_text = '决定：导出格式采用 JSON。'
        new_text = '决定：导出格式改用 NDJSON。'
        current = review('newer', '2025-09-01', new_text, title='Ｅxport  format', **confirmation)
        repeat = review('repeat', '2025-08-01', old_text, **confirmation)
        review('unrelated', '2025-10-01', new_text, title='Export Folder', **confirmation)
        review('outside', '2025-10-01', '决定：导出格式采用 CSV。', namespace='oak', **confirmation)
        review('expired', '2025-07-01', '决定：导出格式采用 XML。', valid_to='2025-07-02', **confirmation)
        stale = review('stale', '2025-10-01', '决定：导出格式采用 YAML。', **confirmation)
        Path(stale['path']).write_text('Updated source.', encoding='utf-8')

        preview = review('old', '2025-01-01', old_text)
        assert preview['status'] == 'preview' and preview['review_due'] and preview['age_days'] >= 180
        assert preview['current_title_matches'] == [
            {'record_id': current['record_id'], 'statement': new_text, 'observed_at': '2025-09-01',
             'valid_from': None, 'valid_to': None, 'same_statement': False},
            {'record_id': repeat['record_id'], 'statement': old_text, 'observed_at': '2025-08-01',
             'valid_from': None, 'valid_to': None, 'same_statement': True}]
        assert not preview['current_title_matches_incomplete'] and not Path(preview['path']).exists()
        before = hub.database.read_bytes()
        same_record = review('repeat', '2025-08-01', old_text)
        assert [item['record_id'] for item in same_record['current_title_matches']] == [current['record_id']]
        assert hub.database.read_bytes() == before
    print('PASS: archive review age, current same-title matches, bounds, scope and source freshness')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    engine = parser.parse_args().engine.resolve()
    asyncio.run(smoke(engine))
    asyncio.run(smoke_native_approval(engine))
    smoke_approval_review(engine)
