#!/usr/bin/env python
"""One recoverable daily entry for Hermes, personal graph and semantic-source upkeep."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

from memory_io import BusyError, FileLock, atomic_json, read_json
from memory_runtime import ensure_memory_runtime
from auto_harvest_memory import Harvester
from memory_errors import describe_error
from memory_settings import default_home, python_path
import mem0_manager as manager

HOME=default_home(__file__)
HUB_CODE=Path(__file__).resolve().parents[1]/'memory-hub'
if not (HUB_CODE/'memory_hub.py').is_file():
    HUB_CODE=Path(__file__).resolve().parents[2]/'memory-hub'
sys.path.insert(0,str(HUB_CODE))
from memory_hub import MemoryHub


def daily(home, hub_config, *, force=False, hermes_batches=None, hub_batches=None, skip_harvest=False, skip_semantic=False):
    hub=MemoryHub(hub_config)
    home=Path(home).resolve()
    today=datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    record=home/'memory/daily_status.json'
    budget=hermes_batches if hermes_batches is not None else hub.config.get('hermes_batches',8)
    if not 0<=budget<=100:
        raise ValueError('Hermes batch budget must be 0-100')
    required = {'knowledge'}
    if not skip_harvest and budget:
        required.add('hermes')
    if not skip_semantic:
        required.add('semantic')
    with FileLock(home/'memory/daily-run.lock',timeout=0):
        previous=read_json(record,{})
        previous_phases = previous.get('phases', {})
        complete = all(previous_phases.get(phase, {}).get('status') == 'ok' for phase in required)
        if not force and previous.get('local_date')==today and previous.get('status')=='ok' and complete:
            return {'status':'already_completed_today','local_date':today},0
        result={'status':'running','local_date':today,'started_at':datetime.now(timezone(timedelta(hours=8))).isoformat(),
                'requested_phases': sorted(required), 'phases':{}}
        problems=[]
        atomic_json(record,result)
        if 'hermes' in required:
            worker=None
            try:
                worker=Harvester(home,max_batches=budget,semantic=not skip_semantic)
                result['phases']['hermes']=worker.run()
                if result['phases']['hermes']['status'] not in {'ok', 'pending'}:
                    problems.append({'phase':'hermes','error_type':'HarvestIncomplete'})
            except Exception as exc:
                details=getattr(worker,'last_error',None) or describe_error(exc,'harvest')
                problems.append({'phase':'hermes',**details})
                result['phases']['hermes']={'status':'error',**details}
            finally:
                manager.close_memory()
            atomic_json(record,result)
        try:
            result['phases']['knowledge']=hub.daily(hub_batches)
            if result['phases']['knowledge']['status']!='ok':
                problems.append({'phase':'knowledge','error_type':'PartialAnalysis'})
        except Exception as exc:
            details=describe_error(exc,'knowledge')
            problems.append({'phase':'knowledge',**details})
            result['phases']['knowledge']={'status':'error',**details}
        atomic_json(record,result)
        if 'semantic' in required:
            try:
                manager.configure(home/'mem0.json')
                reconciliation=manager.reconcile_sources(apply=True)
                health = manager.memory_health()
                status = 'ok' if reconciliation.get('applied') and health.get('status') == 'ok' else 'degraded'
                result['phases']['semantic']={'status':status,'stale_count':reconciliation['stale_count'],
                                             'health':health}
                if status != 'ok':
                    problems.append({'phase':'semantic','error_type':'SemanticMaintenanceIncomplete'})
            except Exception as exc:
                details=describe_error(exc,'semantic')
                problems.append({'phase':'semantic',**details})
                result['phases']['semantic']={'status':'error',**details}
            finally:
                manager.close_memory()
            atomic_json(record,result)
        status = 'error' if problems else 'backlog' if result['phases'].get('hermes', {}).get('status') == 'pending' else 'ok'
        result.update({'status':status,'errors':problems,
                       'finished_at':datetime.now(timezone(timedelta(hours=8))).isoformat()})
        atomic_json(record,result)
        return result, {'ok': 0, 'backlog': 2, 'error': 1}[status]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home',type=Path,default=HOME)
    parser.add_argument('--hub-config',type=Path)
    parser.add_argument('--force',action='store_true')
    parser.add_argument('--hermes-batches',type=int)
    parser.add_argument('--hub-batches',type=int)
    parser.add_argument('--skip-harvest',action='store_true')
    parser.add_argument('--skip-semantic',action='store_true')
    args=parser.parse_args()
    required = ('yaml',) if args.skip_semantic else ('yaml', 'mem0', 'fastembed', 'qdrant_client')
    runtime_home = args.home if args.skip_semantic else HOME
    ensure_memory_runtime(python_path(runtime_home), required=required)
    result,code=daily(args.home,args.hub_config or args.home/'memory-hub/config.json',force=args.force,
        hermes_batches=args.hermes_batches,hub_batches=args.hub_batches,
        skip_harvest=args.skip_harvest,skip_semantic=args.skip_semantic)
    print(json.dumps(result,ensure_ascii=False))
    return code


if __name__=='__main__':
    try:
        raise SystemExit(main())
    except BusyError:
        print(json.dumps({'status':'already_running'}))
    except Exception as exc:
        missing='; missing='+str(exc.name) if isinstance(exc,ModuleNotFoundError) else ''
        print('Daily memory failed: '+type(exc).__name__+missing+'; progress retained.',file=sys.stderr)
        sys.exit(1)
