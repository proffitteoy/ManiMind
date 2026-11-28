'use client';

import { useEffect, useState } from 'react';

type PendingRequest = {attempt_id:number; operation_id:string; request_hash:string;
  identity:{task_id?:string;target?:string}; model?:string;kind:'execution'|'cost';currency?:string|null};
type Production = {
  status: string; phase: string; checkpoint?: string; checkpoint_id: string | null;
  target_version: string; available_actions: string[]; issues: unknown[];
  current_versions: Record<string, {version: string}>;
  links?: Record<string, string>;
  shots?: {shot_id: string; title?: string}[];
  pending_requests?: PendingRequest[];
  unsettled_requests?: PendingRequest[];
};
const labels: Record<string,string> = {
  continue:'继续', approve:'批准当前版本', return:'退回修改', realign:'重新对齐',
  update_timing:'导入实测时间', cancel:'取消执行', reconcile_request:'保存请求对账决定'
};
const phases: Record<string,string> = {
  research:'研究', script:'讲稿与审核', audio:'完整录音与试听', storyboard:'分镜与代表样片',
  render:'分批渲染', final:'最终审核与观看', delivery:'交付'
};

export function ReviewActions({apiBaseUrl, projectId, sessionId}: {
  apiBaseUrl: string; projectId: string; sessionId: string;
}) {
  const [production,setProduction]=useState<Production|null>(null);
  const [busy,setBusy]=useState(false);
  const [message,setMessage]=useState('');
  const [reason,setReason]=useState('');
  const [shot,setShot]=useState('');
  const [listened,setListened]=useState(false);
  const [timing,setTiming]=useState('');
  const [attempt,setAttempt]=useState('');
  const [resolution,setResolution]=useState('response_received');
  const [evidence,setEvidence]=useState('');
  const [providerResponse,setProviderResponse]=useState('');
  const [acceptDuplicateCost,setAcceptDuplicateCost]=useState(false);
  const [invoiceCost,setInvoiceCost]=useState('');
  const [invoiceCurrency,setInvoiceCurrency]=useState('');
  const reconciliationRequests=[...(production?.pending_requests || []),...(production?.unsettled_requests || [])];
  const selectedAttempt=reconciliationRequests.find(row=>String(row.attempt_id)===attempt) || reconciliationRequests[0];
  const base=`${apiBaseUrl}/api/projects/${encodeURIComponent(projectId)}/production`;
  async function refresh() {
    const response=await fetch(base,{cache:'no-store'});
    const body=await response.json();
    if (!response.ok) throw new Error(body.detail || '读取制作状态失败');
    setProduction(body);
  }
  useEffect(()=>{
    refresh().catch(error=>setMessage(String(error)));
    const timer=setInterval(()=>refresh().catch(()=>{}),3000);
    return ()=>clearInterval(timer);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  },[base]);
  useEffect(()=>setListened(false),[production?.current_versions?.audio?.version]);
  useEffect(()=>{
    setEvidence('');setProviderResponse('');setAcceptDuplicateCost(false);setInvoiceCost('');
    setInvoiceCurrency(selectedAttempt?.currency || '');
    setResolution(selectedAttempt?.kind==='cost'?'settle_cost':'response_received');
  },[selectedAttempt?.attempt_id,selectedAttempt?.kind,selectedAttempt?.currency]);

  async function submit(action:string) {
    if (!production) return;
    setBusy(true);setMessage('');
    try {
      let payload:Record<string,unknown>={};
      if (action==='approve') payload={listening_checks:{whole_recording:listened}};
      if (action==='return') payload={reason,shot_id:shot || undefined,
        checkpoint:production.checkpoint || (production.phase==='delivery'?'final':undefined)};
      if (action==='update_timing') payload=JSON.parse(timing);
      if (action==='reconcile_request') {
        if (!selectedAttempt) throw new Error('请选择待对账请求');
        payload={attempt_id:selectedAttempt.attempt_id,operation_id:selectedAttempt.operation_id,
          request_hash:selectedAttempt.request_hash,resolution,evidence,
          accept_duplicate_cost:acceptDuplicateCost};
        if (resolution==='response_received') payload.response=JSON.parse(providerResponse);
        if (resolution==='settle_cost') payload.settlement={cost:Number(invoiceCost),currency:invoiceCurrency};
      }
      const response=await fetch(`${base}/commands`,{method:'POST',headers:{'content-type':'application/json'},
        body:JSON.stringify({action,checkpoint_id:production.checkpoint_id,
          target_version:production.target_version,session_id:sessionId,payload})});
      const body=await response.json();
      if (!response.ok) throw new Error(body.detail || '操作失败');
      setProduction(body);setMessage('操作已保存');
      if (action==='reconcile_request') {setEvidence('');setProviderResponse('');setAcceptDuplicateCost(false);}
    } catch(error) {
      setMessage(error instanceof Error?error.message:String(error));
      await refresh().catch(()=>{});
    } finally {setBusy(false);}
  }
  return <section className='rounded-2xl border bg-white p-5 space-y-4'>
    <h2 className='text-lg font-semibold'>制作进度</h2>
    <p>{production ? `${phases[production.phase] || production.phase} · ${production.status}`:'正在读取'}</p>
    <div className='flex gap-4 flex-wrap'>
      {Object.entries(production?.links || {}).map(([kind,url])=>
        <a key={kind} href={`${apiBaseUrl}${url}`} target='_blank' rel='noreferrer' className='underline'>
          {({audio:'完整试听',video:'观看当前预览',subtitles:'查看字幕'} as Record<string,string>)[kind] || kind}
        </a>)}
    </div>
    {production?.issues?.map((issue,index)=><p key={index} className='text-amber-800'>
      {typeof issue==='string'?issue:JSON.stringify(issue)}
    </p>)}
    {production?.checkpoint==='audio' && production.available_actions.includes('approve') &&
      <label className='block'><input type='checkbox' checked={listened} onChange={event=>setListened(event.target.checked)}/>
        {' '}已完整试听并整体认可这条录音（识别与声学疑点供参考）</label>}
    {production?.available_actions.includes('return') && <div className='space-y-2'>
      <select aria-label='返工镜头' value={shot} onChange={event=>setShot(event.target.value)} className='border rounded p-2'>
        <option value=''>选择返工镜头（讲稿、音频可留空）</option>
        {production.shots?.map(row=><option key={row.shot_id} value={row.shot_id}>{row.title || row.shot_id} · {row.shot_id}</option>)}
      </select>
      <textarea aria-label='修改意见' placeholder='需要修改和保留的内容' value={reason}
        onChange={event=>setReason(event.target.value)} className='block border rounded p-2 w-full'/>
    </div>}
    {production?.available_actions.includes('update_timing') && <details>
      <summary>集中补充实测时间</summary>
      <p className='text-sm'>可一次导入段落采样范围 ranges 和句子、关键词 entries；声音批准会保留。</p>
      <textarea aria-label='实测时间 JSON' value={timing} onChange={event=>setTiming(event.target.value)}
        placeholder='{"ranges":[],"entries":[]}' className='border rounded p-2 w-full font-mono'/>
    </details>}
    {production?.available_actions.includes('reconcile_request') && <div className='space-y-2'>
      <p>请先核对供应商请求记录。保存对账决定不会发送新请求，也不会批准当前作品。</p>
      <select aria-label='待对账请求' value={selectedAttempt?.attempt_id || ''}
        onChange={event=>setAttempt(event.target.value)} className='border rounded p-2'>
        {reconciliationRequests.map(row=><option key={row.attempt_id} value={row.attempt_id}>
          请求 {row.attempt_id} · {row.identity.target || row.identity.task_id} · {row.model || '原模型'}
          {row.kind==='cost'?' · 待确认费用':''}
        </option>)}
      </select>
      <select aria-label='请求对账结果' value={resolution} onChange={event=>{
        setResolution(event.target.value);setAcceptDuplicateCost(false);
      }} className='border rounded p-2'>
        {selectedAttempt?.kind==='cost' ? <option value='settle_cost'>依据账单登记原请求费用</option> : <>
          <option value='response_received'>已取得原请求的完整响应</option>
          <option value='not_executed'>供应商确认原请求未执行</option>
          <option value='retry_authorized'>允许再次请求，可能重复付费</option>
        </>}
      </select>
      <textarea aria-label='请求对账依据' value={evidence} onChange={event=>setEvidence(event.target.value)}
        placeholder='核对记录、供应商回执或人工处置依据' className='block border rounded p-2 w-full'/>
      {resolution==='response_received' && <textarea aria-label='原请求完整响应 JSON'
        value={providerResponse} onChange={event=>setProviderResponse(event.target.value)}
        placeholder='粘贴供应商返回的完整 JSON 响应' className='block border rounded p-2 w-full font-mono'/>}
      {resolution==='retry_authorized' && <label className='block'><input type='checkbox'
        checked={acceptDuplicateCost} onChange={event=>setAcceptDuplicateCost(event.target.checked)}/>
        {' '}我明确允许这条请求再次发送，并承担原请求可能已经计费的情况。</label>}
      {resolution==='settle_cost' && <div className='space-y-2'>
        <p>登记实际账单只更新费用，不会允许重发或改动原处置决定。</p>
        <input aria-label='原请求实际费用' type='number' min='0' step='any' value={invoiceCost}
          onChange={event=>setInvoiceCost(event.target.value)} placeholder='账单金额' className='border rounded p-2'/>
        <input aria-label='原请求费用币种' value={invoiceCurrency} readOnly={Boolean(selectedAttempt?.currency)}
          onChange={event=>setInvoiceCurrency(event.target.value)} placeholder='账单币种' className='border rounded p-2'/>
      </div>}
    </div>}
    <div className='flex gap-3 flex-wrap'>
      {production?.available_actions.map(action=><button key={action} type='button'
        disabled={busy || (action==='approve' && production.checkpoint==='audio' && !listened)
          || (action==='reconcile_request' && (!evidence.trim() || !selectedAttempt
            || (resolution==='response_received' && !providerResponse.trim())
            || (resolution==='retry_authorized' && !acceptDuplicateCost)
            || (resolution==='settle_cost' && (!invoiceCost.trim() || !invoiceCurrency.trim()))))}
        onClick={()=>submit(action)} className='border rounded px-4 py-2 disabled:opacity-40'>
        {labels[action] || action}
      </button>)}
    </div>
    {message && <p role='status'>{message}</p>}
  </section>;
}
