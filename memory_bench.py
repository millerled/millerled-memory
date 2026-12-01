"""Reproducible evidence-retention curves on public session-memory benchmarks."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import random
import statistics
import sys
import tempfile
from time import perf_counter

from session_memory import SessionMemory, render, terms


ROOT = Path(__file__).resolve().parent
RERANK_STRATEGIES = ('cross-encoder', 'cross-encoder-rrf')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def locomo_groups(data):
    import re

    for index, sample in enumerate(data):
        namespace = str(sample.get('sample_id', index))
        conversation = sample['conversation']
        rows = []
        for key, turns in conversation.items():
            if re.fullmatch(r'session_\d+', key):
                for ordinal, turn in enumerate(turns):
                    content = turn['text']
                    if turn.get('blip_caption'):
                        content += '\n[provided image caption] ' + turn['blip_caption']
                    rows.append({'namespace': namespace, 'session_id': key, 'turn_id': turn['dia_id'],
                                 'ordinal': ordinal, 'observed_at': conversation.get(key + '_date_time', ''),
                                 'speaker': turn['speaker'], 'content': content})
        cases = []
        for number, qa in enumerate(sample['qa']):
            expected = set(re.findall(r'D\d+:\d+', ' '.join(qa.get('evidence', []))))
            cases.append({'id': f'{namespace}:{number}', 'query': qa['question'],
                          'category': str(qa['category']), 'expected': expected,
                          'unanswerable': qa['category'] == 5})
        yield namespace, rows, cases


def longmemeval_groups(data):
    for sample in data:
        namespace = str(sample['question_id'])
        rows = []
        for sid, date, turns in zip(sample['haystack_session_ids'], sample['haystack_dates'],
                                    sample['haystack_sessions'], strict=True):
            for ordinal, turn in enumerate(turns):
                rows.append({'namespace': namespace, 'session_id': str(sid),
                             'turn_id': f'{sid}:{ordinal}', 'ordinal': ordinal,
                             'observed_at': date, 'speaker': turn['role'], 'content': turn['content']})
        expected = {f'{sid}:{ordinal}' for sid, turns in zip(sample['haystack_session_ids'], sample['haystack_sessions'], strict=True)
                    for ordinal, turn in enumerate(turns) if turn.get('has_answer') is True}
        yield namespace, rows, [{'id': namespace, 'query': sample['question'],
                                'category': sample['question_type'], 'expected': expected,
                                'expected_sessions': set(map(str, sample.get('answer_session_ids', []))),
                                'unanswerable': namespace.endswith('_abs')}]


def summarize(rows):
    by_config = defaultdict(list)
    for row in rows:
        by_config[(row['strategy'], row['budget_chars'])].append(row)
    output = []
    for (strategy, budget), cases in sorted(by_config.items()):
        latencies = sorted(row['latency_ms'] for row in cases)
        output.append({'strategy': strategy, 'budget_chars': budget, 'questions': len(cases),
                       'evidence_recall': statistics.mean(row['evidence_recall'] for row in cases),
                       'all_evidence_rate': statistics.mean(row['all_evidence'] for row in cases),
                       'mean_context_chars': statistics.mean(row['returned_chars'] for row in cases),
                       'mean_saved_fraction': statistics.mean(row['saved_fraction'] for row in cases),
                       'p95_latency_ms': latencies[min(len(latencies)-1, int(len(latencies)*.95))],
                       'miss_stages': dict(Counter(row['miss_stage'] for row in cases if not row['all_evidence']))})
    return output


def run(dataset, source, engine, output, budgets, strategies, limit, reranker=None):
    if output.exists():
        raise ValueError('Run directory must be new')
    sys.path.insert(0, str(engine / 'scripts'))
    from memory_retrieval import rank_records, lexical_score

    code_paths = {name: ROOT / name for name in ('session_memory.py', 'memory_bench.py')}
    code_paths['memory_retrieval.py'] = engine / 'scripts/memory_retrieval.py'
    reranker_receipt = None
    if any(strategy in RERANK_STRATEGIES for strategy in strategies):
        from importlib.metadata import version
        from session_reranker import order_candidates

        if reranker is None:
            raise ValueError('Rerank strategies require a local cross-encoder')
        code_paths['session_reranker.py'] = ROOT / 'session_reranker.py'
        assets = {path.name: sha(path) for path in (reranker.model_path, reranker.tokenizer_path)}
        reranker_receipt = {'sha256': assets, 'top_k': reranker.top_k,
                            'max_tokens': reranker.max_tokens, 'threads': reranker.threads,
                            'runtime': {name: version(name) for name in ('onnxruntime', 'tokenizers', 'numpy')}}
    frozen_code = {name: path.read_bytes() for name, path in code_paths.items()}
    dataset_hash = sha(source)
    provenance_path = source.with_suffix('.provenance.json')
    provenance = json.loads(provenance_path.read_text(encoding='utf-8')) if provenance_path.is_file() else {}
    if provenance and provenance['sha256'] != dataset_hash:
        raise ValueError('Dataset differs from downloaded provenance receipt')

    raw = json.loads(source.read_text(encoding='utf-8'))
    loader = locomo_groups if dataset == 'locomo' else longmemeval_groups
    groups = list(loader(raw))
    output.mkdir(parents=True)
    (output / 'source').mkdir()
    for name, content in frozen_code.items():
        (output / 'source' / name).write_bytes(content)
    skipped = Counter()
    records = []
    rerank_calls = 0
    started = perf_counter()
    with tempfile.TemporaryDirectory(prefix='session-bench-') as temporary:
        for group_index, (namespace, turns, cases) in enumerate(groups):
            store = SessionMemory(Path(temporary) / f'{group_index}.sqlite')
            store.ingest(turns)
            rows = store.turns(namespace)
            originals = {row['turn_id'] for row in rows}
            full_chars = sum(len(render(row)) for row in rows)
            # Match the current production lexical ranker's title + statement representation.
            lexical_rows = [{**row, 'title': row['speaker'], 'statement': row['content']} for row in rows]
            cases_used = 0
            for case in cases:
                if case['unanswerable']:
                    skipped['unanswerable_requires_reader_evaluation'] += 1
                    continue
                if not case['expected'] or not case['expected'] <= originals:
                    skipped['missing_or_unresolvable_evidence'] += 1
                    continue
                if limit is not None and cases_used >= limit:
                    skipped['per_group_limit'] += 1
                    continue
                cases_used += 1
                bm25 = None
                scores = None
                for strategy in strategies:
                    ranked_at = perf_counter()
                    if strategy in ('lexical', 'lexical-clean'):
                        query = ' '.join(terms(case['query'])) if strategy == 'lexical-clean' else case['query']
                        ranked = rank_records(query, lexical_rows, 'lexical', Path(temporary))[:100]
                    elif strategy == 'head':
                        ranked = rows
                    else:
                        if bm25 is None:
                            bm25 = store.rank(namespace, case['query'])
                            bm25_ms = (perf_counter() - ranked_at) * 1000
                        ranked = bm25
                        if strategy == 'bm25-threshold':
                            threshold_at = perf_counter()
                            query = ' '.join(terms(case['query']))
                            ranked = [r for r in ranked if lexical_score(query, r['speaker']+'\n'+r['content']) >= .2]
                            rank_ms = bm25_ms + (perf_counter() - threshold_at) * 1000
                        elif strategy in RERANK_STRATEGIES:
                            if scores is None:
                                score_at = perf_counter()
                                scores = reranker.score_prefix(case['query'], bm25)
                                score_ms = (perf_counter() - score_at) * 1000
                                rerank_calls += bool(scores)
                            order_at = perf_counter()
                            ranked = order_candidates(bm25, scores, fuse=strategy == 'cross-encoder-rrf')
                            rank_ms = bm25_ms + score_ms + (perf_counter() - order_at) * 1000
                        else:
                            rank_ms = bm25_ms
                    if strategy in ('lexical', 'lexical-clean', 'head'):
                        rank_ms = (perf_counter() - ranked_at) * 1000
                    for budget in budgets:
                        packing_at = perf_counter()
                        result = store.context(namespace, case['query'], budget_chars=budget,
                                               strategy=strategy if strategy in ('session', 'window') else 'bm25',
                                               ranked=ranked)
                        selected = {ref['turn_id'] for ref in result['references']}
                        candidate_units = set(result['expanded_ids'])
                        retained = case['expected'] & selected
                        missing = case['expected'] - selected
                        stage = ('none' if not missing else 'candidate_retrieval'
                                 if not missing <= candidate_units else 'context_budget')
                        records.append({'case_id': case['id'], 'category': case['category'],
                                        'strategy': strategy, 'budget_chars': budget,
                                        'expected_ids': sorted(case['expected']), 'selected_ids': sorted(selected),
                                        'candidate_ids': sorted(candidate_units),
                                        'candidate_missing_ids': sorted(case['expected'] - candidate_units),
                                        'budget_lost_ids': sorted((case['expected'] & candidate_units) - selected),
                                        'returned_chars': result['returned_chars'], 'original_chars': full_chars,
                                        'saved_fraction': 1 - result['returned_chars']/full_chars,
                                        'evidence_recall': len(retained)/len(case['expected']),
                                        'all_evidence': missing == set(), 'miss_stage': stage,
                                        'latency_ms': rank_ms + (perf_counter()-packing_at)*1000})
                        if strategy in RERANK_STRATEGIES:
                            records[-1]['rerank_pool_ids'] = [row['turn_id'] for row in bm25[:len(scores)]]
            print(f'Processed {dataset} group {group_index+1}/{len(groups)}', file=sys.stderr, flush=True)
    if any(path.read_bytes() != frozen_code[name] for name, path in code_paths.items()) or sha(source) != dataset_hash:
        raise ValueError('Source or dataset changed while benchmark was running; discard incomplete run')
    manifest = {'schema_version': 1, 'dataset': dataset, 'dataset_sha256': dataset_hash,
                'dataset_provenance': provenance,
                'dataset_file': source.name, 'budgets_chars': budgets, 'strategies': strategies,
                'per_group_limit': limit, 'candidate_limit': 100,
                'evidence_unit': 'turn' if dataset == 'locomo' else 'has_answer_turn',
                'compression_scope': 'query-dependent lossless-turn selection, measured in characters',
                'reader_accuracy': None, 'token_count': None, 'model_calls': rerank_calls,
                'skipped': dict(skipped), 'groups': len(groups),
                'code_sha256': {name: hashlib.sha256(content).hexdigest() for name, content in frozen_code.items()
                                if name != 'memory_retrieval.py'},
                'lexical_code_sha256': sha(engine / 'scripts/memory_retrieval.py'),
                'created_at': datetime.now(timezone.utc).isoformat(), 'python': platform.python_version(),
                'sqlite': __import__('sqlite3').sqlite_version, 'elapsed_seconds': perf_counter()-started}
    if reranker_receipt:
        for path in (reranker.model_path, reranker.tokenizer_path):
            if sha(path) != assets[path.name]:
                raise ValueError('Model assets changed while benchmark was running')
        manifest['local_reranker'] = reranker_receipt
    (output / 'cases.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
    summary = summarize(records)
    (output / 'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    # Publish the run receipt only after every result file is complete.
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    print(json.dumps(summary, indent=2))


def compare(before, after, output, baseline, candidate):
    if output.exists():
        raise ValueError('Comparison directory must be new')
    manifests = [json.loads((p / 'manifest.json').read_text(encoding='utf-8')) for p in (before, after)]
    for field in ('dataset', 'dataset_sha256', 'per_group_limit', 'evidence_unit', 'candidate_limit'):
        if manifests[0][field] != manifests[1][field]:
            raise ValueError('Incomparable experiment setting: ' + field)
    results = []
    for folder, strategy in ((before, baseline), (after, candidate)):
        rows = [json.loads(line) for line in (folder / 'cases.jsonl').read_text(encoding='utf-8').splitlines()]
        selected = {(r['case_id'], r['budget_chars']): r for r in rows if r['strategy'] == strategy}
        if not selected:
            raise ValueError('Requested strategy has no results')
        results.append(selected)
    if results[0].keys() != results[1].keys():
        raise ValueError('Comparison requires identical cases and budgets')
    changes = []
    for key, old in results[0].items():
        new = results[1][key]
        if old['expected_ids'] != new['expected_ids']:
            raise ValueError('Ground truth changed')
        delta = new['evidence_recall'] - old['evidence_recall']
        changes.append({'case_id': key[0], 'budget_chars': key[1], 'recall_delta': delta,
                        'category': old['category'], 'before_stage': old['miss_stage'], 'after_stage': new['miss_stage'],
                        'gained_ids': sorted(set(new['selected_ids']) & set(new['expected_ids']) - set(old['selected_ids'])),
                        'lost_ids': sorted(set(old['selected_ids']) & set(old['expected_ids']) - set(new['selected_ids']))})
    summary = []
    for budget in sorted({r['budget_chars'] for r in changes}):
        subset = [r for r in changes if r['budget_chars'] == budget]
        groups = defaultdict(list)
        for row in subset:
            group = row['case_id'].rsplit(':', 1)[0] if manifests[0]['dataset'] == 'locomo' else row['case_id']
            groups[group].append(row['recall_delta'])
        aggregates = [(sum(values), len(values)) for values in groups.values()]
        rng = random.Random(42)
        samples = []
        for _ in range(2000):
            sampled = rng.choices(aggregates, k=len(aggregates))
            samples.append(sum(x[0] for x in sampled) / sum(x[1] for x in sampled))
        samples.sort()
        summary.append({'budget_chars': budget, 'cases': len(subset),
                        'improved': sum(r['recall_delta'] > 0 for r in subset),
                        'regressed': sum(r['recall_delta'] < 0 for r in subset),
                        'unchanged': sum(r['recall_delta'] == 0 for r in subset),
                        'mean_recall_delta': statistics.mean(r['recall_delta'] for r in subset),
                        'cluster_bootstrap_95ci': [samples[50], samples[1949]],
                        'bootstrap_clusters': len(groups),
                        'changed_by_category': {category: {
                            'improved': sum(r['category'] == category and r['recall_delta'] > 0 for r in subset),
                            'regressed': sum(r['category'] == category and r['recall_delta'] < 0 for r in subset)}
                            for category in sorted({r['category'] for r in subset})}})
    output.mkdir(parents=True)
    result = {'baseline': baseline, 'candidate': candidate, 'summary': summary,
              'code_changes': {k: [manifests[0]['code_sha256'].get(k), manifests[1]['code_sha256'].get(k)]
                               for k in sorted(manifests[0]['code_sha256'].keys() | manifests[1]['code_sha256'].keys())
                               if manifests[0]['code_sha256'].get(k) != manifests[1]['code_sha256'].get(k)},
              'lexical_engine_code_hashes': [m['lexical_code_sha256'] for m in manifests],
              'environment_changes': {key: [manifests[0].get(key), manifests[1].get(key)]
                                      for key in ('python', 'sqlite') if manifests[0].get(key) != manifests[1].get(key)},
              'attribution_scope': 'observed retrieval/budget stage; causal explanation needs controlled ablation'}
    (output / 'comparison.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    (output / 'changed-cases.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in changes if r['recall_delta']), encoding='utf-8')
    print(json.dumps(result, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    sub = commands.add_parser('run')
    sub.add_argument('--dataset', choices=('locomo', 'longmemeval'), required=True)
    sub.add_argument('--data', type=Path, required=True)
    sub.add_argument('--engine', type=Path, default=ROOT / 'engine')
    sub.add_argument('--output', type=Path, required=True)
    sub.add_argument('--budgets', type=int, nargs='+', default=[2000, 6000, 12000])
    sub.add_argument('--strategies', nargs='+', choices=('lexical', 'lexical-clean', 'bm25', 'bm25-threshold', 'session', 'window', 'head', *RERANK_STRATEGIES),
                     default=['lexical', 'bm25', 'session', 'window'])
    sub.add_argument('--reranker-model', type=Path)
    sub.add_argument('--reranker-tokenizer', type=Path)
    sub.add_argument('--rerank-top-k', type=int, default=40)
    sub.add_argument('--rerank-threads', type=int, default=2)
    sub.add_argument('--limit-per-group', type=int)
    sub = commands.add_parser('compare')
    sub.add_argument('--before', type=Path, required=True)
    sub.add_argument('--after', type=Path, required=True)
    sub.add_argument('--baseline', required=True)
    sub.add_argument('--candidate', required=True)
    sub.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'run':
        if any(not 100 <= value <= 200000 for value in args.budgets):
            parser.error('Character budgets must be 100–200000')
        reranker = None
        if any(strategy in RERANK_STRATEGIES for strategy in args.strategies):
            from session_reranker import LocalReranker

            if not args.reranker_model or not args.reranker_tokenizer:
                parser.error('Rerank strategies require --reranker-model and --reranker-tokenizer')
            reranker = LocalReranker(args.reranker_model.resolve(), args.reranker_tokenizer.resolve(),
                                     top_k=args.rerank_top_k, threads=args.rerank_threads)
        run(args.dataset, args.data.resolve(), args.engine.resolve(), args.output.resolve(),
            args.budgets, args.strategies, args.limit_per_group, reranker)
    else:
        compare(args.before, args.after, args.output, args.baseline, args.candidate)


if __name__ == '__main__':
    main()
