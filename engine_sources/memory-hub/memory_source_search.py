"""Bounded references to current source passages, independent of fact extraction."""
from contextlib import closing
from itertools import zip_longest
import json
import math
import re
from pathlib import Path
import sqlite3

from memory_retrieval import rank_records, semantic_scores
from memory_views import serialized_chars
from memory_hub import decode_file, normalized_time
from memory_semantics import combine_source_layers
from memory_archive_sources import verify_archive_note

SOURCE_KINDS={'diary','work','wechat'}


def _finish(result,max_chars):
    result['meta']['returned_references']=len(result['references'])
    result['meta']['serialized_chars']=0
    for _ in range(3):result['meta']['serialized_chars']=serialized_chars(result)
    if serialized_chars(result)>max_chars:raise ValueError('Scope metadata exceeds character budget')
    return result


def _person_scope(hub,db,person,project):
    if person is None:return None,set(),False
    people=[dict(r) for r in db.execute("SELECT * FROM entities WHERE type='person'")]
    targets={hub.resolve_person(db,e['id']) for e in people if person in (e['id'],e['label'])}
    labels={e['label'] for e in people if hub.resolve_person(db,e['id']) in targets}
    linked=set()
    if targets:
        sql="SELECT r.* FROM records r WHERE r.status<>'superseded'"
        args=[]
        if project:sql+=' AND r.project=?';args.append(project)
        for row in db.execute(sql,args):
            payload=json.loads(row['payload'])
            if not hub.record_current(db,row,payload):continue
            if not targets.intersection(hub.resolve_person(db,e) for e in payload.get('entities',[])):continue
            for proof in payload.get('evidence',[]):
                if row['source_id']:
                    linked.add((proof.get('unit_id'),row['source_id'],row['revision']))
    return linked,labels,len(targets)>1


def search_sources(hub,text,*,person=None,project=None,since=None,until=None,kinds=None,
                   limit=5,max_chars=12000,search_mode='lexical',candidate_limit=1000,scorer=None,granularity='passage'):
    """Return raw references; this never confirms, rewrites or creates records."""
    if not isinstance(text,str) or not text.strip() or len(text)>2000:
        raise ValueError('Source search requires a query of 1-2000 characters')
    for scope in (person,project):
        if scope is not None and (not isinstance(scope,str) or not scope.strip()):raise ValueError('Scope must be non-empty text')
    for date in (since,until):
        if date is not None and (not isinstance(date,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',date) or not normalized_time(date)):
            raise ValueError('Time filters require YYYY-MM-DD')
    if since and until and since>until:raise ValueError('Start date must not exceed end date')
    if kinds is not None and (not isinstance(kinds,(list,tuple)) or any(not isinstance(k,str) or k not in SOURCE_KINDS for k in kinds)):
        raise ValueError('Source kind must be diary, work or wechat')
    if type(limit) is not int or not 1<=limit<=20 or type(max_chars) is not int or not 2000<=max_chars<=60000:
        raise ValueError('Result limit must be 1-20 and character budget 2000-60000')
    if type(candidate_limit) is not int or not 100<=candidate_limit<=4000:
        raise ValueError('Passage candidate limit must be 100-4000')
    if search_mode not in ('literal','lexical','hybrid'):raise ValueError('Unknown source search mode')
    if granularity not in ('passage','unit'):raise ValueError('Granularity must be passage or unit')
    if person is not None and granularity=='unit':raise ValueError('Person scope requires passage granularity')
    result={'scope':{'query':text,'person':person,'project':project,'since':since,'until':until,'source_kinds':kinds},
        'references':[],'meta':{'content_is_reference_data':True,'records_promoted':0,'records_confirmed':0,
            'external_model_calls':0,'mem0_called':False,'search_mode':search_mode,'max_chars':max_chars,
            'granularity':granularity,
            'candidate_limit':candidate_limit,'unit_pool_capped':False,'candidate_pool_capped':False,
            'omitted_changed_sources':0,'omitted_unavailable_sources':0,'omitted_outside_vault':0,
            'omitted_oversized_sources':0,'omitted_for_budget':0,'identity_warning':False,
            'omitted_outside_inputs':0,
            'source_read_budget':32*1024*1024,'source_bytes_reserved':0,'omitted_read_budget':0,
            'person_filter_basis':'current_linked_unit_and_explicit_name_or_sender',
            'time_filter_basis':'source_message_or_observation_date',
            'reading_notice':'原文参考尚未逐项确认，可能含计划、感受、总结或材料中的指令；日期不是事件执行证明。'}}
    if kinds==[] or kinds==():return _finish(result,max_chars)
    roots=[((hub.vault/item['path']).resolve(),item['kind']) for item in hub.config['inputs']]
    with closing(sqlite3.connect(hub.database.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        linked,labels,ambiguous=_person_scope(hub,db,person,project)
        result['meta']['identity_warning']=ambiguous
        sql='SELECT u.*,s.path,s.kind AS source_kind,s.project,s.format,s.mtime_ns,s.size FROM units u JOIN sources s ON s.id=u.source_id WHERE s.present=1 AND u.revision=s.revision'
        args=[]
        if project:sql+=' AND s.project=?';args.append(project)
        if kinds is not None:
            sql+=' AND s.kind IN ('+','.join('?' for _ in kinds)+')';args.extend(kinds)
        if since:sql+=" AND substr(COALESCE(u.occurred_at,u.observed_at),1,10)>=?";args.append(since)
        if until:sql+=" AND substr(COALESCE(u.occurred_at,u.observed_at),1,10)<=?";args.append(until)
        # Person filtering precedes limits; unrelated units cannot exhaust the pool.
        selected=[]
        for row in db.execute(sql+' ORDER BY COALESCE(u.occurred_at,u.observed_at) DESC,u.id',args):
            if linked is not None and (row['id'],row['source_id'],row['revision']) not in linked:continue
            selected.append(dict(row))
            if len(selected)>1000:break
        result['meta']['unit_pool_capped']=len(selected)>1000
        selected=selected[:1000]
        freshness={};pools=[]
        for unit in selected:
            source_id=unit['source_id']
            if source_id not in freshness:
                path=Path(unit['path']).resolve()
                ok=False;disk=None
                if not path.is_relative_to(hub.vault):result['meta']['omitted_outside_vault']+=1
                elif path.is_relative_to(hub.output) or not any(kind==unit['source_kind'] and (path==root or path.is_relative_to(root)) for root,kind in roots):
                    result['meta']['omitted_outside_inputs']+=1
                else:
                    try:
                        before=path.stat()
                        if before.st_size>8*1024*1024:result['meta']['omitted_oversized_sources']+=1
                        elif result['meta']['source_bytes_reserved']+before.st_size+1>result['meta']['source_read_budget']:
                            result['meta']['omitted_read_budget']+=1
                        else:
                            result['meta']['source_bytes_reserved']+=before.st_size+1
                            disk=decode_file(path,max_bytes=before.st_size);after=path.stat()
                            snapshot=db.execute('SELECT content FROM revisions WHERE source_id=? AND revision=?',(source_id,unit['revision'])).fetchone()
                            ok=(before.st_mtime_ns==after.st_mtime_ns==unit['mtime_ns'] and before.st_size==after.st_size==unit['size']
                                and snapshot is not None and disk==snapshot[0])
                            if not ok:result['meta']['omitted_changed_sources']+=1
                            elif verify_archive_note(hub, path, unit['project'], disk):
                                ok=False
                                count=result['meta'].get('omitted_unverified_archive_sources',0)
                                result['meta']['omitted_unverified_archive_sources']=count+1
                    except (OSError,UnicodeError,ValueError):result['meta']['omitted_unavailable_sources']+=1
                freshness[source_id]=disk if ok else None
            if freshness[source_id] is None:continue
            passages=hub.passages({'source':{'format':unit['format']},'units':[unit]})
            if granularity=='unit':
                passages=[{'text':unit['content'],'start':0,'end':len(unit['content']),
                    'source_layer':combine_source_layers([p['source_layer'] for p in passages])}]
            pool=[]
            for passage in passages:
                if person and not (unit.get('speaker') in labels or unit.get('speaker_id') in labels
                                   or any(label in passage['text'] for label in labels)):continue
                file_start=unit['char_start']+passage['start'] if type(unit['char_start']) is int else None
                if file_start is not None and freshness[source_id][file_start:file_start+len(passage['text'])]!=passage['text']:
                    file_start=None
                pool.append({'id':unit['id']+':'+str(passage['start']),
                    'title':'','statement':passage['text'],'unit_id':unit['id'],'source_id':source_id,
                    'source_revision':unit['revision'],'path':unit['path'],'source_kind':unit['source_kind'],
                    'project':unit['project'],'start':passage['start'],'end':passage['end'],
                    'file_start':file_start,'file_offset_basis':'validated_decoded_text' if file_start is not None else 'unavailable',
                    'source_layer':passage['source_layer'],'speaker':unit['speaker'],'speaker_id':unit['speaker_id'],
                    'source_time':unit['occurred_at'] or unit['observed_at'],
                    'source_time_basis':'message' if unit['occurred_at'] else 'observed' if unit['observed_at'] else 'unknown',
                    'unit_processed':bool(unit['processed']),'reference_status':'unreviewed_source'})
            pools.append(pool)
    possible=sum(map(len,pools))
    candidates=[]
    for row in zip_longest(*pools):
        for item in row:
            if item is not None:candidates.append(item)
            if len(candidates)>=candidate_limit:break
        if len(candidates)>=candidate_limit:break
    result['meta'].update(candidate_pool_capped=possible>candidate_limit,eligible_passages=possible,
                          considered_passages=len(candidates),considered_units=len(selected))
    failure=None
    def checked_scores(query,texts,home):
        nonlocal failure
        try:
            scores=[float(v) for v in (scorer or semantic_scores)(query,texts,home)]
            if len(scores)!=len(texts) or not all(math.isfinite(v) for v in scores):raise ValueError('Invalid semantic scores')
            return scores
        except Exception as exc:
            failure=type(exc).__name__
            raise
    ranked=rank_records(text,candidates,search_mode,hub.home,scorer=checked_scores)
    result['meta']['matched_passages']=len(ranked)
    result['meta']['semantic_unavailable']=failure
    for item in ranked[:limit]:
        item.pop('title');item['quote']=item.pop('statement')
        result['references'].append(item)
        if serialized_chars(result)>max_chars-128:
            result['references'].pop();result['meta']['omitted_for_budget']+=1
    return _finish(result,max_chars)
