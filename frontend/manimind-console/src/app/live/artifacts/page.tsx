import { ArtifactCard } from './artifact-card';
import { fetchLiveJson, liveSelection, projectApiPath, SERVER_API_BASE_URL, type LiveSearchParams } from '@/lib/live-api';
import type { RenderEvidence } from '@/lib/live-transform';

export const dynamic = 'force-dynamic';

type EvidenceResponse = {
  evidence: {
    render_evidence: RenderEvidence[];
  } | null;
};

export default async function ArtifactsPage({ searchParams }: { searchParams: Promise<LiveSearchParams> }) {
  const { projectId } = liveSelection(await searchParams);
  const response = await fetchLiveJson<EvidenceResponse>(
    `${SERVER_API_BASE_URL}${projectApiPath(projectId)}/review-evidence`).catch(() => null);
  const items = response?.evidence?.render_evidence ?? [];

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-white">产物浏览</h1>
        <p className="mt-1 text-sm text-slate-400">所有渲染产物，共 {items.length} 项</p>
      </div>

      {items.length === 0 ? (
        <div className="flex flex-col items-center justify-center rounded-2xl border-2 border-dashed border-white/10 py-16 text-slate-400">
          <p className="text-sm">暂无渲染产物。请先执行流水线。</p>
        </div>
      ) : (
        <div className="grid gap-5 md:grid-cols-2 xl:grid-cols-3">
          {items.map((item) => (
            <ArtifactCard key={item.task_id} item={item} projectId={projectId} />
          ))}
        </div>
      )}
    </div>
  );
}
