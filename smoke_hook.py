"""Verify prompt hooks against isolated handoffs, without calling a model."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tomllib

from memoryctl import render_hook
from memory_diagnostics import hook_tokens


def smoke(engine: Path) -> None:
    sys.path.insert(0, str(engine / 'memory-hub'))
    from memory_hub import MemoryHub
    from memory_handoff import preview_handoff
    from memory_views import memory_packet

    with tempfile.TemporaryDirectory(prefix='memory-hook-') as temporary:
        root = Path(temporary)
        vault = root / 'vault'
        vault.mkdir()
        config = root / 'config & 中文.json'
        config.write_text(json.dumps({'vault': str(vault), 'hermes_home': str(root), 'inputs': []}),
                          encoding='utf-8')
        hub = MemoryHub(config)
        project = '合成项目羽栖'
        marker = 'SYNTHETIC-HANDOFF-56f027'
        hub.handoff(project, marker)
        with hub.connect() as db:
            db.execute('UPDATE handoffs SET updated_at=? WHERE project=?',
                       ((datetime.now(timezone.utc) - timedelta(days=31)).isoformat(), project))
        hub.handoff('其他项目', 'OTHER-PROJECT-PRIVATE')
        before = hub.database.read_bytes()

        def invoke(prompt, *, selected=project, path=config, raw=None):
            payload = {'hook_event_name': 'UserPromptSubmit', 'prompt': prompt}
            result = subprocess.run(
                [sys.executable, '-B', str(Path(__file__).with_name('memory_hook.py')),
                 '--config', str(path), '--engine', str(engine), '--project', selected],
                input=raw if raw is not None else json.dumps(payload),
                capture_output=True, text=True, encoding='utf-8', timeout=5, check=True,
            )
            return result

        for prompt in (f'继续{project}', f'请继续项目《{project}》，检查进度', f'Resume {project}'):
            output = invoke(prompt).stdout
            assert marker in output and 'OTHER-PROJECT-PRIVATE' not in output
            envelope = json.loads(output)['hookSpecificOutput']
            assert envelope['hookEventName'] == 'UserPromptSubmit'
            historical = json.loads(envelope['additionalContext'].split('\n', 1)[1])
            assert historical['review_due'] and historical['age_days'] == 31
        for prompt in ('继续', '解释哈希表', f'不要继续{project}', f'解释“继续{project}”这句话',
                       f'继续{project}扩展', '继续其他项目'):
            assert not invoke(prompt).stdout, prompt
        assert not invoke('继续未知项目', selected='未知项目').stdout
        assert not invoke('', raw='[]').stdout
        assert not invoke('', raw='{').stdout
        assert not invoke('', raw='x' * 65537).stdout
        missing = root / 'missing.json'
        unavailable = invoke(f'继续{project}', path=missing)
        assert not unavailable.stdout and 'unavailable' in unavailable.stderr
        assert not missing.exists() and hub.database.read_bytes() == before
        stalled = root / 'stalled-engine' / 'memory-hub'
        stalled.mkdir(parents=True)
        (stalled / 'memory_hub.py').write_text('import time\ntime.sleep(15)\n', encoding='utf-8')
        started = time.monotonic()
        result = subprocess.run(
            [sys.executable, '-B', str(Path(__file__).with_name('memory_hook.py')),
             '--config', str(config), '--engine', str(stalled.parent), '--project', project],
            input=json.dumps({'hook_event_name': 'UserPromptSubmit', 'prompt': f'继续{project}'}),
            capture_output=True, text=True, encoding='utf-8', timeout=5, check=True,
        )
        assert not result.stdout and 'unavailable' in result.stderr and time.monotonic() - started < 4
        hub.handoff(project, '长' * 8000)
        context = json.loads(invoke(f'继续{project}').stdout)['hookSpecificOutput']['additionalContext']
        handoff = json.loads(context.split('\n', 1)[1])
        assert handoff['truncated'] and not handoff['review_due'] and len(handoff['content']) == 6000
        sensitive = '长' * 7000 + '\n密码改成\nSyntheticOnly_Handoff47。'
        try:
            preview_handoff(hub, project, sensitive)
        except ValueError:
            pass
        else:
            raise AssertionError('A credential-containing handoff passed validation')
        with hub.connect() as db:
            db.execute('UPDATE handoffs SET content=? WHERE project=?',(sensitive,project))
        before = hub.database.read_bytes()
        assert not invoke(f'继续{project}').stdout
        packet = memory_packet(hub, project=project)
        assert packet['handoff'] is None and packet['meta']['handoff_omitted_for_credentials']
        assert hub.database.read_bytes() == before
        claude = json.loads(render_hook('claude', engine, config, project))
        assert claude['hooks']['UserPromptSubmit'][0]['hooks'][0]['args'][-1] == 'claude'
        codex = tomllib.loads(render_hook('codex', engine, config, project))
        assert codex['hooks']['UserPromptSubmit'][0]['hooks'][0]['timeout'] == 4
        if os.name == 'nt':
            special = '合成 & 名字有"引号"和单引号\'的项目'
            hub.handoff(special, marker)
            original = hub.database.read_bytes()
            code = tomllib.loads(render_hook('codex', engine, config, special))
            handler = code['hooks']['UserPromptSubmit'][0]['hooks'][0]
            tokens = hook_tokens(handler)
            assert Path(tokens[0]) == Path(sys.executable)
            assert Path(tokens[tokens.index('--config') + 1]) == config
            assert Path(tokens[tokens.index('--engine') + 1]) == engine
            payload = {'hook_event_name': 'UserPromptSubmit', 'prompt': '继续' + special}
            result = subprocess.run(handler['command'], input=json.dumps(payload), capture_output=True,
                                    encoding='utf-8', check=True, timeout=6)
            assert marker in result.stdout and not result.stderr
            assert hub.database.read_bytes() == original
    print('PASS: scoped continuation, project isolation, malformed input, unavailable index, '
          'read-only database, bounded output, and client config parsing')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    smoke(parser.parse_args().engine.resolve())
