'use client';

import { ReviewActions } from '../review/review-actions';
import { useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import { Activity, CheckCircle2, Clock3, Zap } from 'lucide-react';
import { API_BASE_URL, fetchLiveJson, liveSelection, projectApiPath } from '@/lib/live-api';
import { PRODUCTION_STAGES, selectEvents, STAGE_LABELS, type ApiEvent, type ApiExecutionTask,
  type EventsResponse, type Production } from '@/lib/live-transform';

const STAGES = PRODUCTION_STAGES.filter(stage => stage !== 'done');

export default function ExecutionPage() {
  const searchParams = useSearchParams();
  const { projectId, sessionId } = liveSelection(Object.fromEntries(searchParams.entries()));
  const base = `${API_BASE_URL}${projectApiPath(projectId)}`;
  const [currentStage, setCurrentStage] = useState('prestart');
  const [events, setEvents] = useState<ApiEvent[]>([]);
  const [tasks, setTasks] = useState<ApiExecutionTask[]>([]);
  const [error, setError] = useState('');
  const eventsEndRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let active = true;
    async function pollStatus() {
      try {
        const [production, eventResponse] = await Promise.all([
          fetchLiveJson<Production>(`${base}/production`),
          fetchLiveJson<EventsResponse>(`${base}/events?${new URLSearchParams({ session_id: sessionId, limit: '50' })}`)
        ]);
        if (!active) return;
        setCurrentStage(production.status === 'complete' ? 'done' : production.phase);
        setTasks(production.task_results ?? []);
        setEvents(selectEvents(eventResponse));
        setError('');
      } catch (error) {
        if (active) setError(error instanceof Error ? error.message : String(error));
      }
    }
    setCurrentStage('prestart'); setTasks([]); setEvents([]);
    void pollStatus();
    const timer = setInterval(pollStatus, 3000);
    return () => { active = false; clearInterval(timer); };
  }, [base, sessionId]);

  useEffect(() => {
    eventsEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [events]);

  const completed = tasks.filter((t) => t.status === 'completed').length;
  const total = tasks.length || 1;
  const progress = currentStage === 'done' ? 100 : Math.round((completed / total) * 100);

  const stageIdx = currentStage === 'done' ? STAGES.length : STAGES.indexOf(currentStage);

  return (
    <div className="space-y-8">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white">执行控制</h1>
          <p className="mt-1 text-sm text-slate-400">启动 pipeline 并监控执行进度</p>
        </div>

      </div>


      <ReviewActions key={`${projectId}:${sessionId}`} apiBaseUrl={API_BASE_URL} projectId={projectId} sessionId={sessionId} />
      {error && (
        <div role='alert' className="rounded-xl border border-red-500/30 bg-red-500/10 px-4 py-3 text-sm text-red-300">
          {error}
        </div>
      )}

      <div className="rounded-2xl border border-white/10 bg-white/5 p-6 backdrop-blur">
        <div className="flex items-center justify-between">
          <span className="text-sm font-medium text-slate-300">总体进度</span>
          <span className="text-sm font-semibold text-white">{progress}%</span>
        </div>
        <div className="mt-3 h-2.5 overflow-hidden rounded-full bg-white/10">
          <div
            className="h-full rounded-full bg-gradient-to-r from-indigo-500 to-purple-500 transition-all duration-500"
            style={{ width: `${progress}%` }}
          />
        </div>

        <div className="mt-6 flex items-center gap-1">
          {STAGES.map((stage, idx) => (
            <div key={stage} className="flex flex-1 flex-col items-center">
              <div
                className={`flex h-8 w-8 items-center justify-center rounded-full text-xs font-bold ${
                  idx < stageIdx
                    ? 'bg-emerald-500 text-white'
                    : idx === stageIdx
                    ? 'bg-indigo-500 text-white ring-2 ring-indigo-400/50'
                    : 'bg-white/10 text-slate-500'
                }`}
              >
                {idx < stageIdx ? (
                  <CheckCircle2 className="h-4 w-4" />
                ) : idx === stageIdx ? (
                  <Zap className="h-4 w-4" />
                ) : (
                  <Clock3 className="h-3.5 w-3.5" />
                )}
              </div>
              <span className="mt-1.5 text-[10px] text-slate-400">{STAGE_LABELS[stage]}</span>
            </div>
          ))}
        </div>
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <div className="rounded-2xl border border-white/10 bg-white/5 p-5 backdrop-blur">
          <div className="flex items-center gap-2">
            <Activity className="h-4 w-4 text-indigo-400" />
            <h3 className="text-sm font-semibold text-slate-300">活跃任务</h3>
          </div>
          <div className="mt-3 space-y-2">
            {tasks
              .filter((t) => t.status === 'in_progress')
              .map((t) => (
                <div key={t.id} className="flex items-center gap-2 rounded-lg bg-white/5 px-3 py-2">
                  <Zap className="h-3.5 w-3.5 text-amber-400" />
                  <span className="text-sm text-white">{t.active_form || t.subject}</span>
                  <span className="ml-auto text-xs text-slate-400">{t.owner_role}</span>
                </div>
              ))}
            {tasks.filter((t) => t.status === 'in_progress').length === 0 && (
              <p className="text-xs text-slate-500">无活跃任务</p>
            )}
          </div>
        </div>

        <div className="rounded-2xl border border-white/10 bg-white/5 p-5 backdrop-blur">
          <div className="flex items-center gap-2">
            <Activity className="h-4 w-4 text-emerald-400" />
            <h3 className="text-sm font-semibold text-slate-300">事件日志</h3>
          </div>
          <div className="mt-3 max-h-64 space-y-1.5 overflow-y-auto">
            {events.slice(-20).map((ev, idx) => (
              <div key={idx} className="flex items-start gap-2 text-xs">
                <span className="shrink-0 rounded bg-white/10 px-1.5 py-0.5 font-mono text-slate-400">
                  {ev.event}
                </span>
                {ev.role_id && <span className="text-indigo-300">{ev.role_id}</span>}
                {ev.stage && <span className="text-slate-500">@{ev.stage}</span>}
              </div>
            ))}
            <div ref={eventsEndRef} />
            {events.length === 0 && <p className="text-xs text-slate-500">暂无事件</p>}
          </div>
        </div>
      </div>
    </div>
  );
}
