"""Bounded, source-backed read views over the existing local memory hub.

Inspired by llwwds' category dispatch and source/index separation. This is an
independent implementation; it imports no MemOS or knowledge-vault code.
"""
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from memory_freshness import FreshnessChecker, effective_status
from memory_reading import evidence_reading_annotations, unit_source_layer
from memory_excerpt import select_evidence_window
from memory_sensitive import contains_credential

CATEGORIES = ('event', 'relation', 'decision', 'preference', 'workflow', 'experience')
OPTIONAL = ('feelings', 'candidates')
FOLDERS = {'event':'事件', 'relation':'关系', 'decision':'决策', 'preference':'偏好候选',
           'workflow':'工作流', 'experience':'工作经历'}


def serialized_chars(value):
    # Match the actual CLI serialization, including separators and spaces.
    return len(json.dumps(value, ensure_ascii=False))


def excerpt(text, limit):
    text = text or ''
    return text[:limit], len(text) > limit


def _display_terms(db, record, focus):
    """Literal display cues only; no new identities, inference or search ranking."""
    if focus is None:return [],'none'
    values=[]
    if not isinstance(focus,str):raise ValueError('Display focus must be text')
    named=db.execute('SELECT label FROM entities WHERE id=?',(focus,)).fetchone()
    text=named['label'] if named else focus
    origin='explicit_query'
    if 1<=len(text)<=80:values.append(text)
    values.extend(re.findall(r'[A-Za-z0-9][A-Za-z0-9_.-]{1,79}',text))
    values.extend(re.split(r'[\s,，。！？!?；;：:、()（）【】\[\]]+',text))
    terms=list(dict.fromkeys(value for value in values if isinstance(value,str) and 1<=len(value)<=80))[:8]
    return terms,origin if terms else 'none'


def compact_record(hub, record, *, freshness=None, audit=None, focus=None):
    """Verify excerpts against current units before handing them to another agent."""
    checker = freshness or FreshnessChecker(hub, audit)
    evidence = []
    with hub.read_connect() as db:
        stored = db.execute('SELECT * FROM records WHERE id=?', (record.get('id'),)).fetchone()
        if not stored:
            return None
        payload = json.loads(stored['payload'])
        # The indexed row owns identity, project, status and revision at read time.
        authoritative = {**payload, **dict(stored)}
        authoritative.pop('payload', None)
        if record.get('_current_effective'):
            status = effective_status(stored['status'], payload, checker.validity_at or datetime.now(timezone.utc))
            if status is None:
                return None
            authoritative['status'] = status
        authoritative['evidence'] = payload.get('evidence')
        proofs = authoritative.get('evidence') or []
        if not proofs:
            return None
        fresh = checker.verify_record(db, {**dict(stored), 'status': authoritative['status']}, payload)
        if not fresh['current']:
            return None
        annotations = evidence_reading_annotations(db,authoritative)
        terms,focus_origin = _display_terms(db,authoritative,focus)
        for proof in proofs:
            unit = db.execute('SELECT u.*,s.path,s.present,s.format,s.revision AS current_revision FROM units u '
                              'JOIN sources s ON s.id=u.source_id WHERE u.id=?', (proof.get('unit_id'),)).fetchone()
            quote = proof.get('quote')
            start = proof.get('start')
            if (not unit or not unit['present'] or unit['revision'] != unit['current_revision']
                or not isinstance(quote, str) or not quote.strip() or type(start) is not int or start < 0
                or unit['content'][start:start+len(quote)] != quote
                or authoritative.get('source_id') and (authoritative['source_id'] != unit['source_id']
                                                        or authoritative['revision'] != unit['revision'])):
                return None
            if len(evidence) < 3:
                window = select_evidence_window(quote,start,terms=terms,limit=180)
                evidence.append({**window,'unit_id':unit['id'], 'source_id':unit['source_id'], 'path':unit['path'],
                    'source_revision':unit['revision'], 'focus_origin':focus_origin,
                    'focus_is_evidence':False,
                    'window_source_layer':unit_source_layer(unit['format'],unit['content'],window['start'],window['end']),
                    'speaker':unit['speaker'], 'speaker_id':unit['speaker_id'],
                    'occurred_at':unit['occurred_at'], 'observed_at':unit['observed_at']})
    display = {**authoritative, **annotations, **{key:record[key] for key in (
        'human_additions', 'claim_attribution', 'time_basis', 'resolved_entities',
        'identity_ambiguous', 'note_path', 'retrieval_match', 'current_source') if key in record}}
    statement, shortened = excerpt(display.get('statement'), 480)
    additions, additions_shortened = excerpt(display.get('human_additions'), 400)
    state = {'stored_status': stored['status']} if stored['status'] != display['status'] else {}
    return {**state, 'id':display['id'], 'kind':display['kind'], 'title':display['title'], 'statement':statement,
            'statement_truncated':shortened, 'status':display['status'], 'claim_type':display.get('claim_type'),
            'claim_attribution':display.get('claim_attribution'), 'project':display.get('project'),
            'occurred_at':display.get('occurred_at'), 'observed_at':display.get('observed_at'),
            'time_basis':display.get('time_basis'), 'resolved_entities':display.get('resolved_entities', []),
            'identity_ambiguous':display.get('identity_ambiguous', False), 'note_path':display.get('note_path'),
            'evidence':evidence, 'omitted_evidence':max(0,len(proofs)-3), 'retrieval_match':display.get('retrieval_match'),
            'human_additions':additions, 'human_additions_truncated':additions_shortened,
            'based_on':display.get('based_on', []), 'relation_type':display.get('relation_type'),
            'title_origin':display.get('title_origin'), 'title_is_evidence':False,
            'title_truncated':display.get('title_truncated', False),
            'source_layer':display.get('source_layer', 'unknown'),
            'declared_source_layer':display.get('declared_source_layer', 'unknown'),
            'source_layer_basis':display.get('source_layer_basis'),
            'event_status':display.get('event_status', 'unspecified'),
            'planned_at':display.get('planned_at'),
            'possible_plan_in_excerpt':display.get('possible_plan_in_excerpt', False),
            'possible_plan_in_title':display.get('possible_plan_in_title', False),
            'time_review_required':display.get('time_review_required', False),
            'claim_scope_review_required':display.get('claim_scope_review_required', False),
            'reading_notices':display.get('reading_notices', []), 'source_freshness':fresh}


def memory_packet(hub, text=None, *, person=None, project=None, since=None, until=None,
                  categories=None, per_category=5, max_chars=12000, search_mode='lexical',
                  freshness=None, audit=None):
    if not any(v and str(v).strip() for v in (text, person, project, since, until)):
        raise ValueError('Memory packet requires an explicit query, person, project or date scope')
    if not 1 <= per_category <= 20 or not 2000 <= max_chars <= 60000:
        raise ValueError('Per-category limit must be 1-20; character budget must be 2000-60000')
    chosen = list(dict.fromkeys(CATEGORIES if categories is None else categories))
    if any(c not in CATEGORIES+OPTIONAL for c in chosen):
        raise ValueError('Unknown memory category')
    checker = freshness or FreshnessChecker(hub, audit, validity_at=datetime.now(timezone.utc))
    query_text = text if text and str(text).strip() else None
    result = {'scope':{'query':text, 'person':person, 'project':project, 'since':since, 'until':until},
        'categories':{c:[] for c in chosen}, 'handoff':None,
        'meta':{'model_calls':0, 'mem0_called':False, 'current_only':True, 'identity_warning':False,
                'per_category':per_category, 'max_chars':max_chars, 'omitted_for_budget':0,
                'omitted_unverifiable':0, 'omitted_subjective':0, 'handoff_omitted_for_budget':False,
                'search_mode':search_mode, 'generated_at':datetime.now(timezone.utc).isoformat(),
                'content_is_reference_data':True,
                'handoff_basis':'manual_project_handoff_not_source_verified' if project else None,
                'source_freshness':checker.snapshot()}}
    pools = {}
    # Project continuation gives the explicit handoff priority over extra excerpts.
    # Date/person filters do not establish relevance for an undated handoff.
    if project and not person and not since and not until:
        handoff = hub.handoff(project)
        if handoff and contains_credential(handoff['content']):
            result['meta']['handoff_omitted_for_credentials'] = True
        elif handoff:
            result['handoff'] = handoff
            if serialized_chars(result) > max_chars-256:
                result['handoff'] = None
                result['meta']['handoff_omitted_for_budget'] = True
    for category in chosen:
        view = category if category in OPTIONAL else 'facts'
        rows = hub.query(query_text, person=person, project=project, since=since, until=until,
                         limit=min(1000, per_category*4), view=view, search_mode=search_mode,
                         kinds=None if category in OPTIONAL else [category], freshness=checker)
        pools[category] = []
        for row in rows:
            if category not in OPTIONAL and row.get('claim_type') in ('feeling', 'inference'):
                result['meta']['omitted_subjective'] += 1
                continue
            item = compact_record(hub, row, freshness=checker,focus=query_text if query_text is not None else person)
            if item is None:
                result['meta']['omitted_unverifiable'] += 1
            else:
                pools[category].append(item)
        pools[category] = pools[category][:per_category]
    result['meta']['source_freshness'] = checker.snapshot()
    if serialized_chars(result) > max_chars-256 and result.get('handoff') is not None:
        result['handoff'] = None
        result['meta']['handoff_omitted_for_budget'] = True
    if serialized_chars(result) > max_chars-256:
        raise ValueError('Scope metadata alone exceeds the requested character budget')
    # Round-robin admission prevents the first category exhausting all room.
    # Reserve room for the final character counter, omitted counters and warnings.
    for index in range(per_category):
        for category in chosen:
            if index >= len(pools[category]):
                continue
            item = pools[category][index]
            result['categories'][category].append(item)
            if serialized_chars(result) > max_chars-256:
                result['categories'][category].pop()
                result['meta']['omitted_for_budget'] += 1
            elif item['identity_ambiguous']:
                result['meta']['identity_warning'] = True
    result['meta']['returned_records'] = sum(map(len,result['categories'].values()))
    result['meta']['serialized_chars'] = 0
    for _ in range(3):
        result['meta']['serialized_chars'] = serialized_chars(result)
    if serialized_chars(result) > max_chars:
        raise ValueError('Scope metadata alone exceeds the requested character budget')
    return result


def evidence_graph(hub, person, *, project=None, since=None, until=None, hops=1, limit=20,
                   include_candidates=False, freshness=None, audit=None):
    if not person or not person.strip() or hops not in (1,2) or not 1 <= limit <= 50:
        raise ValueError('Graph requires a person, 1-2 hops and a record limit of 1-50')
    checker = freshness or FreshnessChecker(hub, audit, validity_at=datetime.now(timezone.utc))
    stale_before = checker.audit.get('stale_records', 0)
    with hub.read_connect() as db:
        entities = {e['id']:dict(e) for e in db.execute('SELECT * FROM entities')}
        canonical = {eid:hub.resolve_person(db,eid) for eid in entities}
    seeds = sorted({canonical[eid] for eid,e in entities.items()
                    if e['type']=='person' and person in (eid,e['label'])})
    rows = hub.query(project=project, since=since, until=until, limit=1000,
                     view='all' if include_candidates else 'facts', freshness=checker)
    source_pool_may_be_truncated = len(rows)==1000
    if not include_candidates:
        rows = [r for r in rows if r.get('claim_type') not in ('feeling','inference')]
    scoped_entities = {eid for row in rows for eid in row['resolved_entities']}
    seeds = [eid for eid in seeds if eid in scoped_entities]
    adjacency = defaultdict(list)
    for row in rows:
        for eid in row['resolved_entities']:
            if eid in entities:
                adjacency[eid].append(row)
    entity_depth = {eid:0 for eid in seeds}
    frontier = set(seeds)
    records, rejected, hit_limit = {}, set(), False
    for depth in range(1, hops+1):
        next_frontier = set()
        for eid in sorted(frontier):
            for row in adjacency[eid]:
                if row['id'] in records or row['id'] in rejected:
                    continue
                if len(records) >= limit:
                    hit_limit = True
                    continue
                if len(set(entity_depth).union(row['resolved_entities'])) > 200:
                    hit_limit = True
                    continue
                item = compact_record(hub,row,freshness=checker,focus=person)
                if item is None:
                    rejected.add(row['id'])
                    continue
                item['depth'] = depth
                records[row['id']] = item
                for other in row['resolved_entities']:
                    if other in entities and other not in entity_depth:
                        entity_depth[other] = depth
                        next_frontier.add(other)
        frontier = next_frontier
    nodes = [{'id':eid, 'label':entities[eid]['label'], 'type':entities[eid]['type'], 'depth':depth,
              'seed':eid in seeds} for eid,depth in sorted(entity_depth.items(), key=lambda pair:(pair[1],pair[0]))]
    edges, relations = [], []
    for item in records.values():
        for eid in item['resolved_entities']:
            if eid in entity_depth:
                edges.append({'from':eid,'to':item['id'],'type':'mentioned_in'})
        endpoints = item['resolved_entities']
        if item['kind']=='relation' and len(endpoints)==2 and all(entities.get(e,{}).get('type')=='person' for e in endpoints):
            relations.append({'from':endpoints[0],'to':endpoints[1], 'record_id':item['id'],
                              'type':item['relation_type'], 'status':item['status'],
                              'claim_type':item['claim_type'], 'direction':'unspecified'})
    return {'scope':{'person':person,'project':project,'since':since,'until':until},
            'seeds':seeds, 'entities':nodes, 'records':list(records.values()), 'edges':edges, 'relations':relations,
            'meta':{'model_calls':0, 'mem0_called':False, 'hops':hops, 'record_limit':limit,
                    'current_only':True, 'includes_candidates':include_candidates, 'identity_warning':len(seeds)>1,
                    'record_limit_reached':hit_limit, 'source_pool_may_be_truncated':source_pool_may_be_truncated,
                    'omitted_unverifiable':len(rejected) + checker.audit.get('stale_records', 0) - stale_before,
                    'automatic_identity_merges':0,
                    'source_freshness':checker.snapshot(),
                    'edge_meaning':'mentioned_in links a named entity to a source-backed record; it is not a social relation',
                    'hop_meaning':'one hop follows entity → record → entity; cycles do not repeat records'}}


def publish_graph(hub, graph):
    """Publish a generated, editable Obsidian snapshot using existing safe writes."""
    from memory_hub import uid
    scope = graph['scope']
    title = scope['person']+'的证据网络'
    key = json.dumps({'scope':scope, 'hops':graph['meta']['hops'],
                      'includes_candidates':graph['meta']['includes_candidates']}, sort_keys=True, ensure_ascii=False)
    path = hub.output/'证据网络'/hub.filename(title,uid('evidence-graph:'+key))
    body = '# '+title.replace('\n',' ')+'\n\n共同提及只表示材料中同时出现，不代表朋友、合作或亲密关系。\n\n'
    body += '范围：项目 '+str(scope['project'] or '未限定')+'；'+str(scope['since'] or '不限起始日')+' 至 '+str(scope['until'] or '不限结束日')+'。\n'
    body += '这是生成时的快照；重新查询 graph 会复核已登记依据，新内容需先登记。\n'
    notice=graph['meta'].get('source_freshness',{}).get('notice')
    if notice:body += '\n来源提示：'+notice+'\n'
    if graph['meta']['identity_warning']:
        body += '\n同名对应多个独立身份；此处没有自动合并，请按身份 ID 核对。\n'
    if graph['meta']['record_limit_reached'] or graph['meta']['source_pool_may_be_truncated']:
        body += '\n本页达到读取上限，不代表完整网络。\n'
    body += '\n## 人物与主题\n'
    for entity in graph['entities']:
        folder = '人物' if entity['type']=='person' else '主题'
        body += '\n- '+hub.note_link(folder,entity['label'],entity['id'])+'；身份 `'+entity['id']+'`；距离 '+str(entity['depth'])+'。'
    body += '\n\n## 有依据的记录\n'
    for item in graph['records']:
        body += '\n- '+hub.note_link(FOLDERS[item['kind']],item['title'],item['id'])+'；'+item['status']+' / '+str(item['claim_type'])+'；'+str(item['occurred_at'] or item['observed_at'] or '时间未知')+'。\n'
        if item.get('reading_notices'):
            body += '  阅读提示：'+'；'.join(item['reading_notices'])+'\n'
        for proof in item['evidence']:
            source = Path(proof['path']).relative_to(hub.vault).as_posix()
            body += '  > '+proof['quote'].replace('\n','\n  > ')+'\n\n  来源 [['+source.removesuffix('.md')+']]；单元 `'+proof['unit_id']+'`；范围 '+str(proof['start'])+'–'+str(proof['end'])+'。\n'
            if proof.get('quote_truncated'):
                body += '  展示窗口省略了完整证据的部分前后文；字面命中仅选择展示位置，不能证明本条要点。\n'
    if not graph['records']:
        body += '\n此范围暂时没有可返回的记录，不能据此认定现实中不存在关系或事件。\n'
    hub.write_generated(path,{'type':'evidence-graph','scope':scope,'hops':graph['meta']['hops']},body)
    return str(path)
