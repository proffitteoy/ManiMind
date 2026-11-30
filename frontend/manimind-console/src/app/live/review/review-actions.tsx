'use client';

import { useEffect, useRef, useState } from 'react';
import { ApiError, fetchLiveJson, projectApiPath } from '@/lib/live-api';
import { STAGE_LABELS, type Production, type NarrativeRoute } from '@/lib/live-transform';
const labels: Record<string,string> = {
  continue:'继续', approve:'批准当前版本', return:'退回修改', realign:'重新对齐',
  update_timing:'导入实测时间', cancel:'取消执行', reconcile_request:'保存请求对账决定'
};
export function ReviewActions({apiBaseUrl, projectId, sessionId}: {
  apiBaseUrl: string; projectId: string; sessionId: string;
}) {
  const [latest,setProduction]=useState<Production|null>(null);
  const [draft,setDraft]=useState<Production|null>(null);
  const [conflict,setConflict]=useState(false);
  const [freshAfterConflict,setFreshAfterConflict]=useState(true);
  const production=draft || latest;
  const changed=Boolean(draft && latest &&
    (draft.checkpoint_id!==latest.checkpoint_id || draft.target_version!==latest.target_version));
  const needsReview=conflict || changed;
  const [busy,setBusy]=useState(false);
  const submitting=useRef(false);
  const [cancelBusy,setCancelBusy]=useState(false);
  const cancelling=useRef(false);
  const fetchSequence=useRef(0);
  const [message,setMessage]=useState('');
  const [reason,setReason]=useState('');
  const [shot,setShot]=useState('');
  const [listened,setListened]=useState(false);
  const [timing,setTiming]=useState('');
  const [routeDraft,setRouteDraft]=useState<NarrativeRoute|null>(null);
  const [attempt,setAttempt]=useState('');
  const [resolution,setResolution]=useState('response_received');
  const [evidence,setEvidence]=useState('');
  const [providerResponse,setProviderResponse]=useState('');
  const [acceptDuplicateCost,setAcceptDuplicateCost]=useState(false);
  const [invoiceCost,setInvoiceCost]=useState('');
  const [invoiceCurrency,setInvoiceCurrency]=useState('');
  const reconciliationRequests=[...(production?.pending_requests || []),...(production?.unsettled_requests || [])];
  const selectedAttempt=attempt ? reconciliationRequests.find(row=>String(row.attempt_id)===attempt) : reconciliationRequests[0];
  const base=`${apiBaseUrl}${projectApiPath(projectId)}/production`;
  function beginDraft() {
    if (!draft && latest) {
      setDraft(latest);
      if (selectedAttempt) setAttempt(String(selectedAttempt.attempt_id));
    }
  }
  async function refresh(force=false) {
    if (submitting.current && !force) return;
    const sequence=++fetchSequence.current;
    const body=await fetchLiveJson<Production>(base);
    if (sequence===fetchSequence.current) {setProduction(body);setFreshAfterConflict(true);}
  }
  useEffect(()=>{
    refresh().catch(error=>setMessage(String(error)));
    const timer=setInterval(()=>refresh().catch(()=>{}),3000);
    return ()=>{clearInterval(timer);fetchSequence.current++;};
  // eslint-disable-next-line react-hooks/exhaustive-deps
  },[base]);
  useEffect(()=>setListened(false),[production?.current_versions?.audio?.version]);
  const requestResolution=selectedAttempt?.kind==='cost'?'settle_cost':resolution;
  const requestCurrency=selectedAttempt?.currency || invoiceCurrency;

  async function submit(action:string) {
    if (!production || needsReview || submitting.current) return;
    submitting.current=true;
    const sequence=++fetchSequence.current;
    setBusy(true);setMessage('');
    try {
      let payload:Record<string,unknown>={};
      if (action==='approve') payload=production.checkpoint==='narrative'
        ? {route:routeDraft} : {listening_checks:{whole_recording:listened}};
      if (action==='return') payload={reason,shot_id:shot || undefined,
        checkpoint:production.checkpoint || (production.phase==='delivery'?'final':undefined)};
      if (action==='update_timing') payload=JSON.parse(timing);
      if (action==='reconcile_request') {
        if (!selectedAttempt) throw new Error('请选择待对账请求');
        payload={attempt_id:selectedAttempt.attempt_id,operation_id:selectedAttempt.operation_id,
          request_hash:selectedAttempt.request_hash,resolution:requestResolution,evidence,
          accept_duplicate_cost:acceptDuplicateCost};
        if (requestResolution==='response_received') payload.response=JSON.parse(providerResponse);
        if (requestResolution==='settle_cost') payload.settlement={cost:Number(invoiceCost),currency:requestCurrency};
      }
      const body=await fetchLiveJson<Production>(`${base}/commands`,{method:'POST',headers:{'content-type':'application/json'},
        body:JSON.stringify({action,checkpoint_id:production.checkpoint_id,
          target_version:production.target_version,session_id:sessionId,payload})});
      if (sequence!==fetchSequence.current) return;
      setProduction(body);setDraft(null);setRouteDraft(null);setConflict(false);setMessage('操作已保存');
      if (action==='return') {setReason('');setShot('');}
      if (action==='update_timing') setTiming('');
      if (action==='reconcile_request') {
        setEvidence('');setProviderResponse('');setAcceptDuplicateCost(false);setInvoiceCost('');
      }
    } catch(error) {
      if (sequence!==fetchSequence.current) return;
      setMessage(error instanceof Error?error.message:String(error));
      if (error instanceof ApiError && error.status===409) {
        setDraft(production);setConflict(true);setFreshAfterConflict(false);
        await refresh(true).catch(()=>setMessage('版本冲突，最新状态读取失败；请刷新状态后核对。'));
      }
    } finally {submitting.current=false;setBusy(false);}
  }
  async function cancel() {
    if (!latest || cancelling.current) return;
    cancelling.current=true;setCancelBusy(true);
    const sequence=++fetchSequence.current;
    try {
      const body=await fetchLiveJson<Production>(`${base}/commands`,{method:'POST',headers:{'content-type':'application/json'},
        body:JSON.stringify({action:'cancel',checkpoint_id:latest.checkpoint_id,
          target_version:latest.target_version,session_id:sessionId,payload:{}})});
      if (sequence===fetchSequence.current) {setProduction(body);setMessage('已请求取消执行');}
    } catch(error) {
      setMessage(error instanceof Error?error.message:String(error));
      await refresh(true).catch(()=>{});
    } finally {cancelling.current=false;setCancelBusy(false);}
  }
  return <section className='rounded-2xl border bg-white p-5 space-y-4'>
    <h2 className='text-lg font-semibold'>制作进度</h2>
    <p>{latest ? `${STAGE_LABELS[latest.phase] || latest.phase} · ${latest.status}`:'正在读取'}</p>
    {needsReview && <div role='alert' className='rounded-xl border border-amber-300 bg-amber-50 p-4 space-y-2'>
      <p>制作版本已变化。你的输入已保留，请核对后继续；操作不会自动重试。</p>
      <p className='break-all text-sm'>编辑时：{draft?.checkpoint_id || '尚无检查点'} / {draft?.target_version}</p>
      <p className='break-all text-sm'>最新：{latest?.checkpoint_id || '尚无检查点'} / {latest?.target_version}</p>
      <p className='text-sm'>版本：{JSON.stringify(draft?.current_versions || {})} → {JSON.stringify(latest?.current_versions || {})}</p>
      <button type='button' disabled={busy || !latest || !freshAfterConflict} onClick={()=>{
        if (selectedAttempt) setAttempt(String(selectedAttempt.attempt_id));
        setDraft(latest);setConflict(false);setMessage('已保留输入，请再次确认操作。');
      }} className='border rounded px-3 py-2'>已核对最新版本，保留输入继续</button>
    </div>}
    <div className='flex gap-4 flex-wrap'>
      {Object.entries(production?.links || {}).map(([kind,url])=>
        <a key={kind} href={`${apiBaseUrl}${url}`} target='_blank' rel='noreferrer' className='underline'>
          {({audio:'完整试听',video:'观看当前预览',subtitles:'查看字幕'} as Record<string,string>)[kind] || kind}
        </a>)}
    </div>
    {production?.issues?.map((issue,index)=><p key={index} className='text-amber-800'>
      {typeof issue==='string'?issue:JSON.stringify(issue)}
    </p>)}
    <fieldset disabled={busy} className='space-y-4'>
    {production?.checkpoint==='narrative' && production.narrative_options && <div className='space-y-4'>
      <p>核心问题：{production.narrative_options.creative_brief.central_question}</p>
      <p>传播目标：{production.narrative_options.creative_brief.communication_goal}</p>
      <fieldset className='space-y-3'>
        <legend className='font-medium'>选择一条叙事路线</legend>
        {production.narrative_options.routes.map(route=><label key={route.id} className='block border rounded p-3'>
          <input type='radio' name='narrative-route' checked={routeDraft?.id===route.id}
            onChange={()=>{beginDraft();setRouteDraft({...route,content_ids:[...route.content_ids],narrative_arc:[...route.narrative_arc]});}}/>
          {' '}<strong>{route.title}</strong>
          <p className='mt-2'>{route.rationale}</p>
          <ol className='list-decimal pl-5'>{route.narrative_arc.map((beat,index)=><li key={index}>{beat}</li>)}</ol>
          <p className='mt-2'>最后回答：{route.ending_answer}</p>
        </label>)}
      </fieldset>
      {routeDraft && <fieldset className='space-y-3'>
        <legend className='font-medium'>按你的想法修改这条路线</legend>
        {(['central_question','throughline','ending_answer'] as const).map(key=><label key={key} className='block'>
          {({central_question:'核心问题',throughline:'如何推进主线',ending_answer:'最终给观众的答案'})[key]}
          <textarea value={routeDraft[key]} onChange={event=>{beginDraft();setRouteDraft({...routeDraft,[key]:event.target.value});}}
            className='block border rounded p-2 w-full'/>
        </label>)}
        <label className='block'>叙事顺序（每行一步）
          <textarea value={routeDraft.narrative_arc.join('\n')}
            onChange={event=>{beginDraft();setRouteDraft({...routeDraft,narrative_arc:event.target.value.split('\n')});}}
            className='block border rounded p-2 w-full'/>
        </label>
      </fieldset>}
      <details open>
        <summary className='font-medium'>核对内容取舍</summary>
        <ul className='space-y-3 mt-3'>{production.narrative_options.content_selection.map(item=><li key={item.id} className='border rounded p-3'>
          <strong>{({KEEP:'主线必讲',SUPPORT:'按需辅助',OMIT:'本期不讲'})[item.decision]} · {item.title}</strong>
          <p>{item.reason}</p>
          {item.required_conditions.length>0 && <p>必要条件：{item.required_conditions.join('；')}</p>}
          {routeDraft && item.decision==='SUPPORT' && <label>
            <input type='checkbox' checked={routeDraft.content_ids.includes(item.id)} onChange={event=>{beginDraft();setRouteDraft({
              ...routeDraft,content_ids:event.target.checked?[...routeDraft.content_ids,item.id]:routeDraft.content_ids.filter(id=>id!==item.id)});}}/>
            {' '}在选中路线中使用
          </label>}
          {item.sources.length>0 && <details><summary>查看来源引文</summary>
            {item.sources.map((source,index)=><blockquote key={index} className='my-2 border-l-2 pl-3'>{source.quote}</blockquote>)}
          </details>}
        </li>)}</ul>
      </details>
      <p>确认后批准这条路线，才会开放写稿；需要重新取舍时，可在下方填写修改意见退回。</p>
    </div>}
    {production?.checkpoint==='audio' && production.available_actions.includes('approve') &&
      <label className='block'><input type='checkbox' checked={listened} onChange={event=>{beginDraft();setListened(event.target.checked);}}/>
        {' '}已完整试听并整体认可这条录音（识别与声学疑点供参考）</label>}
    {production?.available_actions.includes('return') && <div className='space-y-2'>
      <select aria-label='返工镜头' value={shot} onChange={event=>{beginDraft();setShot(event.target.value);}} className='border rounded p-2'>
        <option value=''>选择返工镜头（讲稿、音频可留空）</option>
        {production.shots?.map(row=><option key={row.shot_id} value={row.shot_id}>{row.title || row.shot_id} · {row.shot_id}</option>)}
      </select>
      <textarea aria-label='修改意见' placeholder='需要修改和保留的内容' value={reason}
        onChange={event=>{beginDraft();setReason(event.target.value);}} className='block border rounded p-2 w-full'/>
    </div>}
    {production?.available_actions.includes('update_timing') && <details>
      <summary>集中补充实测时间</summary>
      <p className='text-sm'>可一次导入段落采样范围 ranges 和句子、关键词 entries；声音批准会保留。</p>
      <textarea aria-label='实测时间 JSON' value={timing} onChange={event=>{beginDraft();setTiming(event.target.value);}}
        placeholder='{"ranges":[],"entries":[]}' className='border rounded p-2 w-full font-mono'/>
    </details>}
    {production?.available_actions.includes('reconcile_request') && <div className='space-y-2'>
      <p>请先核对供应商请求记录。保存对账决定不会发送新请求，也不会批准当前作品。</p>
      <select aria-label='待对账请求' value={selectedAttempt?.attempt_id || ''}
        onChange={event=>{
          beginDraft();setAttempt(event.target.value);setEvidence('');setProviderResponse('');
          setAcceptDuplicateCost(false);setInvoiceCost('');setInvoiceCurrency('');setResolution('response_received');
        }} className='border rounded p-2'>
        {!selectedAttempt && <option value=''>原请求已变化，请重新选择</option>}
        {reconciliationRequests.map(row=><option key={row.attempt_id} value={row.attempt_id}>
          请求 {row.attempt_id} · {row.identity.target || row.identity.task_id} · {row.model || '原模型'}
          {row.kind==='cost'?' · 待确认费用':''}
        </option>)}
      </select>
      <select aria-label='请求对账结果' value={requestResolution} onChange={event=>{
        beginDraft();setResolution(event.target.value);setAcceptDuplicateCost(false);
      }} className='border rounded p-2'>
        {selectedAttempt?.kind==='cost' ? <option value='settle_cost'>依据账单登记原请求费用</option> : <>
          <option value='response_received'>已取得原请求的完整响应</option>
          <option value='not_executed'>供应商确认原请求未执行</option>
          <option value='retry_authorized'>允许再次请求，可能重复付费</option>
        </>}
      </select>
      <textarea aria-label='请求对账依据' value={evidence} onChange={event=>{beginDraft();setEvidence(event.target.value);}}
        placeholder='核对记录、供应商回执或人工处置依据' className='block border rounded p-2 w-full'/>
      {requestResolution==='response_received' && <textarea aria-label='原请求完整响应 JSON'
        value={providerResponse} onChange={event=>{beginDraft();setProviderResponse(event.target.value);}}
        placeholder='粘贴供应商返回的完整 JSON 响应' className='block border rounded p-2 w-full font-mono'/>}
      {requestResolution==='retry_authorized' && <label className='block'><input type='checkbox'
        checked={acceptDuplicateCost} onChange={event=>{beginDraft();setAcceptDuplicateCost(event.target.checked);}}/>
        {' '}我明确允许这条请求再次发送，并承担原请求可能已经计费的情况。</label>}
      {requestResolution==='settle_cost' && <div className='space-y-2'>
        <p>登记实际账单只更新费用，不会允许重发或改动原处置决定。</p>
        <input aria-label='原请求实际费用' type='number' min='0' step='any' value={invoiceCost}
          onChange={event=>{beginDraft();setInvoiceCost(event.target.value);}} placeholder='账单金额' className='border rounded p-2'/>
        <input aria-label='原请求费用币种' value={requestCurrency} readOnly={Boolean(selectedAttempt?.currency)}
          onChange={event=>{beginDraft();setInvoiceCurrency(event.target.value);}} placeholder='账单币种' className='border rounded p-2'/>
      </div>}
    </div>}
    <div className='flex gap-3 flex-wrap'>
      {production?.available_actions.filter(action=>action!=='cancel').map(action=><button key={action} type='button'
        disabled={busy || needsReview || (action==='approve' && production.checkpoint==='narrative' && (!routeDraft
            || !routeDraft.central_question.trim() || !routeDraft.throughline.trim() || !routeDraft.ending_answer.trim()
            || !routeDraft.narrative_arc.length || routeDraft.narrative_arc.some(beat=>!beat.trim())))
          || (action==='approve' && production.checkpoint==='audio' && !listened)
          || (action==='reconcile_request' && (!evidence.trim() || !selectedAttempt
            || (requestResolution==='response_received' && !providerResponse.trim())
            || (requestResolution==='retry_authorized' && !acceptDuplicateCost)
            || (requestResolution==='settle_cost' && (!invoiceCost.trim() || !requestCurrency.trim()))))}
        onClick={()=>submit(action)} className='border rounded px-4 py-2 disabled:opacity-40'>
        {labels[action] || action}
      </button>)}
    </div>
    </fieldset>
    {(busy || latest?.available_actions.includes('cancel')) && <button type='button'
      disabled={cancelBusy || !latest} onClick={cancel} className='border rounded px-4 py-2 disabled:opacity-40'>
      {labels.cancel}
    </button>}
    {message && <p role='status'>{message}</p>}
  </section>;
}
