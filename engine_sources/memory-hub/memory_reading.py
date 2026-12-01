"""Read-side explanations without changing historical records or evidence."""
import re
from memory_semantics import source_layer_for_span, combine_source_layers, statement_needs_claim_review

LAYERS={'primary','derived','mixed','unknown'}
EVENT_STATES={'planned','completed','ongoing','recalled','unspecified'}
PLAN_WORDS=re.compile(r'计划|打算|准备(?:去|做|买|开始|明天)|考虑(?:去|做|买)|想(?:先|去|把|做|买)')
HARVEST_MARKDOWN = 'hermes-harvest-markdown'


def unit_source_layer(format_name, text, start, end):
    if format_name == HARVEST_MARKDOWN:
        return 'derived'
    if format_name == 'markdown':
        return source_layer_for_span(text, start, end)
    return 'unknown'


def reading_annotations(record):
    origin=record.get('title_origin')
    if origin not in ('source_excerpt','manual_workflow_label'):
        origin='manual_workflow_label' if record.get('kind')=='workflow' and not record.get('source_id') and record.get('based_on') else 'legacy_unreviewed'
    layer=record.get('source_layer')
    if layer not in LAYERS:layer='unknown'
    event=record.get('event_status')
    if event not in EVENT_STATES:event='unspecified'
    notices=[]
    if origin=='legacy_unreviewed':notices.append('历史索引标题未逐项核对，事实以原文引句为准。')
    if layer=='unknown':notices.append('未标明原始转写或后加总结层，不能认定是原始口述。')
    elif layer in ('derived','mixed'):notices.append('证据包含后加总结，不能当成原始口述的独立证明。')
    evidence=record.get('evidence') if isinstance(record.get('evidence'),list) else []
    legacy_long_excerpt=statement_needs_claim_review(record.get('statement') or '') or any(statement_needs_claim_review(item.get('quote',''))
                            for item in evidence if isinstance(item,dict) and isinstance(item.get('quote'),str))
    claim_scope_review_required='claim_scope_review' in (record.get('validation_warnings') or []) or legacy_long_excerpt
    if claim_scope_review_required:
        notices.append('摘录较长或包含多个句子，需逐句核对归属，未自动按整段中的感受词分类。')
    if event=='planned':notices.append('这是计划陈述，计划日期不代表已经执行。')
    possible_plan=event=='unspecified' and bool(PLAN_WORDS.search(record.get('statement') or ''))
    if possible_plan:notices.append('摘录含计划用语，需核对它是否属于本条要点及是否执行。')
    possible_plan_title=event=='unspecified' and origin=='legacy_unreviewed' and bool(PLAN_WORDS.search(record.get('title') or ''))
    if possible_plan_title:notices.append('历史标题含计划提示，需核对原文；标题不能证明已经执行。')
    time_review=(possible_plan or possible_plan_title) and bool(record.get('occurred_at'))
    if time_review:notices.append('历史发生日期尚未针对计划语义重审，不能据此证明执行日期。')
    return {'title_origin':origin,'title_is_evidence':False,
            'title_truncated':record.get('title_truncated') is True,
            'source_layer':layer,'event_status':event,'planned_at':record.get('planned_at'),
            'possible_plan_in_excerpt':possible_plan,'time_review_required':time_review,
            'possible_plan_in_title':possible_plan_title,
            'claim_scope_review_required':claim_scope_review_required,
            'reading_notices':notices}


def evidence_reading_annotations(db, record):
    """Re-read source layer from exact current DB evidence units, without file or model access."""
    result=reading_annotations(record)
    proofs=record.get('evidence') if isinstance(record.get('evidence'),list) else []
    layers=[]
    harvest_evidence = False
    for proof in proofs:
        if not isinstance(proof,dict):
            layers.append('unknown');continue
        unit_id=proof.get('unit_id');quote=proof.get('quote')
        start=proof.get('start');end=proof.get('end')
        if not isinstance(unit_id,str) or not isinstance(quote,str) or not quote or type(start) is not int or type(end) is not int or end-start!=len(quote):
            layers.append('unknown');continue
        try:
            row=db.execute('SELECT u.content,s.format FROM units u JOIN sources s ON s.id=u.source_id WHERE u.id=?',(unit_id,)).fetchone()
        except Exception:
            row=None
        if not row or not isinstance(row['content'],str):
            layers.append('unknown');continue
        content=row['content']
        if start<0 or end>len(content) or content[start:end]!=quote:
            layers.append('unknown');continue
        harvest_evidence |= row['format'] == HARVEST_MARKDOWN
        layers.append(unit_source_layer(row['format'], content, start, end))
    current_layer='unknown' if 'unknown' in layers else combine_source_layers(layers)
    declared=record.get('source_layer')
    if declared not in LAYERS:declared='unknown'
    result['declared_source_layer']=declared
    result['source_layer']=current_layer
    result['source_layer_basis']='current_harvest_markdown' if harvest_evidence else 'current_unit_headings'
    # Replace layer-related notices based on current verified evidence while
    # retaining all unrelated historical reading notices.
    result['reading_notices']=[notice for notice in result['reading_notices']
        if notice not in ('未标明原始转写或后加总结层，不能认定是原始口述。','证据包含后加总结，不能当成原始口述的独立证明。')]
    if current_layer=='unknown':
        result['reading_notices'].append('未标明原始转写或后加总结层，不能认定是原始口述。')
    elif current_layer in ('derived','mixed'):
        result['reading_notices'].append('证据包含后加总结，不能当成原始口述的独立证明。')
    return result
