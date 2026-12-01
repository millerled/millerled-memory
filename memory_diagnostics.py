"""Read-only diagnostics with explicit unknown and degraded states."""

from base64 import b64decode
from collections import Counter
from datetime import datetime, timezone
from importlib.metadata import version
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
import time
import tomllib


ROOT = Path(__file__).resolve().parent


def hook_tokens(hook):
    if 'args' in hook:
        return [hook['command'], *hook['args']]
    command = hook.get('command', '')
    if os.name == 'nt' and (match := re.search(r' -EncodedCommand ([A-Za-z0-9+/=]+)$', command)):
        try:
            wrapper = b64decode(match[1], validate=True).decode('utf-16-le')
        except ValueError:
            return []
        launch = re.search(r"(?m)^\$start\.FileName = '((?:[^'\n]|'')*)'\n"
                           r"\$start\.Arguments = '((?:[^'\n]|'')*)'$", wrapper)
        if launch is None:
            return []
        executable, arguments = (value.replace("''", "'") for value in launch.groups())
        return [executable, *[part.strip('"') for part in shlex.split(arguments, posix=False)]]
    if 'memory_hook.py' not in command:
        return []
    return [part.strip('"') for part in shlex.split(command, posix=os.name != 'nt')]


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def source_audit(hub):
    from memory_freshness import FreshnessChecker

    checker = FreshnessChecker(hub)
    reasons = Counter()
    with hub.read_connect() as db:
        for row in db.execute("SELECT * FROM records WHERE status<>'superseded'"):
            result = checker.verify_record(db, row, json.loads(row['payload']))
            if not result['current']:
                reasons[result['reason']] += 1
    return {'status': 'degraded' if reasons else 'ok',
            'counts': checker.snapshot(), 'reasons': dict(reasons)}


def diagnose(engine, config, *, verify_sources=False, verify_session_index=False,
             project_root=None, backup_root=None):
    checks = {}

    def inspect(name, operation):
        try:
            checks[name] = operation()
        except Exception as exc:
            checks[name] = {'status': 'error', 'error_type': type(exc).__name__}
        return checks[name]

    def dependencies():
        required = {'mcp': '2.0.0', 'PyYAML': '6.0.3', 'backports.zstd': '1.8.1'}
        installed = {name: version(name) for name in required}
        return {'status': 'ok' if installed == required else 'degraded',
                'installed': installed, 'lock_present': (ROOT / 'uv.lock').is_file(),
                'module_version': tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version'],
                'python': sys.version.split()[0]}

    inspect('runtime', dependencies)

    def binding():
        sys.path.insert(0, str(engine / 'memory-hub'))
        from memory_hub import MemoryHub

        hub = MemoryHub(config, initialize=False)
        if not hub.vault.is_dir():
            raise FileNotFoundError('Vault unavailable')
        with hub.read_connect() as db:
            integrity = db.execute('PRAGMA quick_check').fetchall()
            if [tuple(row) for row in integrity] != [('ok',)]:
                raise ValueError('Index integrity failure')
            counts = {table: db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                      for table in ('sources', 'units', 'records', 'handoffs')}
            pending = db.execute('SELECT COUNT(*) FROM units u JOIN sources s ON s.id=u.source_id '
                                 'WHERE s.present=1 AND u.revision=s.revision AND u.processed=0').fetchone()[0]
        result = {'status': 'ok', 'config': str(config), 'database': str(hub.database),
                  'vault': str(hub.vault), 'counts': counts, 'pending_units': pending}
        return result

    bound = inspect('index', binding)
    if bound['status'] == 'ok':
        from memory_hub import MemoryHub

        hub = MemoryHub(config, initialize=False)
        home = hub.home
        if verify_sources:
            inspect('sources', lambda: source_audit(hub))
        else:
            checks['sources'] = {'status': 'unknown', 'reason': 'use doctor --verify-sources'}

        def maintenance():
            path = home / 'memory/daily_status.json'
            if not path.is_file():
                return {'status': 'unknown', 'reason': 'no maintenance receipt'}
            receipt = read_json(path)
            finished = receipt.get('finished_at')
            age = None
            if finished:
                completed = datetime.fromisoformat(finished)
                age = (datetime.now(timezone.utc) - completed).total_seconds() / 3600
            state = receipt.get('status', 'unknown')
            phases = {key: value.get('status') for key, value in receipt.get('phases', {}).items()}
            healthy = state == 'ok' and age is not None and 0 <= age <= 48 and all(
                phase in (None, 'ok') for phase in phases.values())
            return {'status': 'ok' if healthy else 'degraded',
                    'recorded_status': state, 'last_finished_at': finished,
                    'age_hours': round(age, 2) if age is not None else None,
                    'stale_after_hours': 48,
                    'phases': phases,
                    'errors': [{'phase': item.get('phase'), 'error_type': item.get('error_type')}
                               for item in receipt.get('errors', [])]}

        inspect('maintenance', maintenance)

        def nightly():
            receipt_path = home / 'logs/nightly-receipt.json'
            progress_path = home / 'logs/nightly-progress.json'
            if not receipt_path.is_file() and not progress_path.is_file():
                return {'status': 'unknown', 'reason': 'no nightly receipt'}
            receipt = read_json(receipt_path) if receipt_path.is_file() else {}
            progress = read_json(progress_path) if progress_path.is_file() else {}
            active = (progress.get('status') == 'running' and
                      (not receipt.get('finished') or progress['started'] > receipt['finished']))
            current = progress if active else receipt or progress
            state = current.get('status', 'unknown')
            timestamp = current.get('finished') or current.get('started')
            age = None
            if timestamp:
                # Legacy nightly receipts use wall-clock time on the host.
                moment = datetime.fromisoformat(timestamp).astimezone(timezone.utc)
                age = (datetime.now(timezone.utc) - moment).total_seconds() / 3600
            status = ('error' if state == 'failed' else 'ok' if state == 'ok' and
                      age is not None and 0 <= age <= 48 else 'degraded')
            queue = current.get('harvest_queue', {})
            steps = {step['step']: step['rc'] for step in current.get('steps', [])}
            return {'status': status, 'recorded_status': state, 'timestamp': timestamp,
                    'age_hours': round(age, 2) if age is not None else None,
                    'active_step': current.get('active_step'),
                    'harvest_queue': {key: queue[key] for key in ('status', 'pending_chars') if key in queue},
                    'lifecycle_steps': {key: steps.get(key) for key in
                                        ('promote-plan', 'promote-extract', 'decay', 'promote-apply', 'cards-index')}}

        # The daily receipt can cover only the knowledge phase of the full nightly chain.
        if any((home / 'logs' / name).is_file() for name in ('nightly-progress.json', 'nightly-receipt.json')):
            inspect('nightly', nightly)

        def queue():
            sys.path.insert(0, str(engine / 'scripts'))
            from auto_harvest_memory import Harvester

            if not (home / 'state.db').is_file():
                return {'status': 'unknown', 'reason': 'session history not included'}
            result = Harvester(home, semantic=False).status()
            state = ('degraded' if result.get('last_error') or result.get('resumable_batches') else
                     'backlog' if result.get('pending_messages') else 'ok')
            return {'status': state,
                    **{key: result.get(key) for key in ('watermark', 'pending_messages', 'pending_chars',
                                                       'resumable_batches', 'child_messages_skipped')},
                    'has_last_error': bool(result.get('last_error'))}

        inspect('session_queue', queue)
        if verify_session_index:
            def session_integrity():
                started = time.monotonic()
                try:
                    with sqlite3.connect((home / 'state.db').as_uri() + '?mode=ro', uri=True) as db:
                        db.set_progress_handler(lambda: time.monotonic() - started > 30, 100000)
                        issues = [row[0] for row in db.execute('PRAGMA quick_check')]
                except sqlite3.OperationalError:
                    if time.monotonic() - started >= 30:
                        return {'status': 'unknown', 'reason': 'session check exceeded 30 second budget'}
                    raise
                valid = issues == ['ok']
                known = issues == ['malformed inverted index for FTS5 table main.messages_fts_trigram']
                return {'status': 'ok' if valid else 'degraded',
                        'defects': 0 if valid else len(issues),
                        'snapshot_index_rebuild_supported': known,
                        'elapsed_seconds': round(time.monotonic() - started, 2)}

            inspect('session_integrity', session_integrity)
        else:
            checks['session_integrity'] = {'status': 'unknown', 'reason': 'use doctor --verify-session-index'}
        backup_root = backup_root or home / 'memory/backups'

    def backups():
        if backup_root is None or not backup_root.is_dir():
            return {'status': 'unknown', 'reason': 'no backup directory'}
        manifests = list(backup_root.glob('*/manifest.json'))
        receipts = list(backup_root.glob('*/restore-check.json'))
        latest = max(manifests, key=lambda p: p.stat().st_mtime) if manifests else None
        restored = max(receipts, key=lambda p: p.stat().st_mtime) if receipts else None
        manifest = read_json(latest) if latest else {}
        receipt = read_json(restored) if restored else {}
        quality = receipt.get('source_quality', receipt.get('knowledge', {}))
        quality_ok = (quality.get('status') == 'ok' if 'status' in quality
                      else bool(quality) and quality.get('unverified_records', 0) == 0
                      and not quality.get('source_budget_exhausted'))
        paired = bool(latest and receipt.get('source_backup')
                      and Path(receipt['source_backup']).resolve() == latest.parent.resolve())
        healthy = (manifest.get('status') == 'complete' and bool(manifest.get('sha256'))
                   and receipt.get('status') == 'ok' and quality_ok and paired)
        return {'status': 'ok' if healthy else 'degraded',
                'latest_backup': str(latest.parent) if latest else None,
                'backup_created_at': manifest.get('created_at'),
                'content_hashes_present': bool(manifest.get('sha256')),
                'latest_restore': str(restored.parent) if restored else None,
                'latest_backup_restore_pair_matches': paired,
                'restore_status': receipt.get('status', 'unknown'),
                'restore_quality': receipt.get('source_quality', receipt.get('knowledge'))}

    inspect('recovery', backups)

    def hooks():
        if project_root is None:
            return {'status': 'unknown', 'reason': 'use --project-root to inspect client configuration'}
        results = {}
        for name, path in (('codex', project_root / '.codex/config.toml'),
                           ('claude', project_root / '.claude/settings.json')):
            if not path.is_file():
                results[name] = {'configured': False}
                continue
            text = path.read_text(encoding='utf-8-sig')
            data = tomllib.loads(text) if name == 'codex' else json.loads(text)
            handlers = [hook for group in data.get('hooks', {}).get('UserPromptSubmit', [])
                        for hook in group.get('hooks', [])]
            owned = [tokens for tokens in map(hook_tokens, handlers)
                     if any(part.endswith('memory_hook.py') for part in tokens)]
            launch_paths_valid = True
            binding_matches = True
            for tokens in owned:
                launch_paths_valid &= Path(tokens[0]).is_file()
                script = next((part for part in tokens if part.endswith('memory_hook.py')), '')
                launch_paths_valid &= Path(script).is_file()
                for flag in ('--engine', '--config'):
                    argument = Path(tokens[tokens.index(flag) + 1])
                    launch_paths_valid &= argument.exists()
                    if flag == '--config':
                        binding_matches &= argument.resolve() == config.resolve()
            results[name] = {'configured': bool(owned), 'matching_handlers': len(owned),
                             'launch_paths_valid': launch_paths_valid, 'binding_matches': binding_matches,
                             'runtime_execution': 'unknown', 'trust': 'unknown'}
        return {'status': 'ok' if all(r.get('configured') and r.get('launch_paths_valid')
                                    and r.get('binding_matches') for r in results.values()) else 'degraded',
                'clients': results}

    inspect('hooks', hooks)
    states = {check['status'] for check in checks.values()}
    status = 'error' if 'error' in states else 'degraded' if states & {'backlog', 'degraded', 'unknown'} else 'ok'
    return {'status': status, 'generated_at': datetime.now(timezone.utc).isoformat(),
            'checks': checks, 'model_calls': 0, 'scope': 'local diagnostics; no semantic accuracy score'}
