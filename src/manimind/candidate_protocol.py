"""Versioned candidate inputs; provider transcripts are archived at settled boundaries."""
from __future__ import annotations

import copy
import json


def enabled(plan=None, *, scope=None):
    work = (scope or {}).get('work')
    if work is None and plan is not None:
        work = (plan.production_context or {}).get('active_work')
    return (work or {}).get('candidate_protocol') == 1


def edit_schema():
    """Explicit object fields also work with strict CLI structured output."""
    text = {'type':'string'}
    number = {'type':'number'}
    obj = lambda properties, required: {'type':'object','properties':properties,'required':required,
                                         'additionalProperties':False}
    item = obj({'id':text,'kind':{'type':'string','enum':['label','formula','point','edge','table']},
                'text':text,'x':number,'y':number,'x2':number,'y2':number,'radius':number,
                'color':text,'size':number,'rows':{'type':'array','items':{'type':'array','items':text}}},
               ['id','kind'])
    action = obj({'kind':{'type':'string','enum':['display','move','highlight','reveal']},
                  'target':text,'at':number,'duration':number,'x':number,'y':number,'color':text},
                 ['kind','target','at'])
    return obj({'base_revision':text,'input_ref':text,
        'spec_or_patch':obj({'source':text,
            'html':obj({'css':text,'markup':text,'cue_code':text},['markup']),
            'math':obj({'objects':{'type':'array','items':item},'actions':{'type':'array','items':action}},['objects']),
            'patch':obj({'old':text,'new':text,'field':text},['old','new'])},[])},
        ['base_revision','input_ref','spec_or_patch'])


def prepare_edit(value, previous, *, role, shot=None):
    """Produce source without changing the active candidate or a failed draft."""
    if not isinstance(value,dict):
        raise ValueError('candidate_input_invalid')
    value = {k:v for k,v in value.items() if v is not None}
    if len(value)!=1 or not set(value) <= {'source','html','math','patch'}:
        raise ValueError('candidate_input_requires_one_source_html_math_or_patch')
    if 'patch' in value:
        if not isinstance(value['patch'],dict):
            raise ValueError('candidate_patch_invalid')
        patch = {k:v for k,v in value['patch'].items() if v is not None}
        if set(patch)-{'old','new','field'}:
            raise ValueError('candidate_patch_fields_unsupported')
        if not previous:
            raise ValueError('candidate_patch_input_missing')
        old, new, field = patch.get('old'), patch.get('new'), patch.get('field') or ''
        if not isinstance(old,str) or not old or not isinstance(new,str):
            raise ValueError('candidate_patch_invalid')
        value = copy.deepcopy(previous['input'])
        if set(value)=={'source'}:
            if field:
                slots = json.loads(value['source'])
                target = slots.get(field)
                if field not in {'css','markup','cue_code'} or not isinstance(target,str):
                    raise ValueError('candidate_patch_field_invalid')
                if target.count(old)!=1:
                    raise ValueError('patch_fragment_must_be_unique')
                slots[field] = target.replace(old,new,1)
                value['source'] = json.dumps(slots,ensure_ascii=False)
            else:
                if value['source'].count(old)!=1:
                    raise ValueError('patch_fragment_must_be_unique')
                value['source'] = value['source'].replace(old,new,1)
        elif set(value)=={'html'}:
            field = field or 'markup'
            if field not in {'css','markup','cue_code'} or not isinstance(value['html'].get(field),str):
                raise ValueError('candidate_patch_field_invalid')
            if value['html'][field].count(old)!=1:
                raise ValueError('patch_fragment_must_be_unique')
            value['html'][field] = value['html'][field].replace(old,new,1)
        else:
            raise ValueError('structured_math_patch_requires_complete_replacement')
    if 'source' in value:
        source = value['source']
        if not isinstance(source,str) or not source.strip():
            raise ValueError('empty_candidate')
    else:
        if role!='html_worker' or not shot:
            raise ValueError('structured_candidate_requires_html_shot')
        from .swiss_production import content_slots
        source = json.dumps(content_slots(value,shot),ensure_ascii=False,indent=2)
    return {'input':value,'source':source}


def shot_state_payload(payload):
    """Keep the current shot and its mathematical evidence, not the whole film."""
    names = ('project_id','project_title','audience','narrative_contract','current_source',
             'segment','task','scene_class','render_quality','render_backend','swiss_shot',
             'storyboard_entry','research_summary','glossary_terms','formula_catalog',
             'repair_feedback','visual_preparation','math_spec','required_math_conditions',
             'mathematical_constraints','source_evidence','visual_elements')
    result = {k:payload[k] for k in names if payload.get(k) is not None}
    # These fields already contain the shot-local source/mathematical conditions.
    # Never substring-truncate them or silently discard an unsupported condition.
    result['candidate_protocol'] = 1
    result['html_content_contract'] = {
        'html':'markup is the editable content inside the host-owned head/chart/card shell; css and cue_code are local extensions',
        'math':'objects label/formula/point/edge/table; actions display/move/highlight/reveal; formula text is literal Unicode, TeX requires local-code extension',
        'source':'complete source is the escape hatch for Manim/SVG and existing complex HTML slots; all normal checks still apply'}
    return result
