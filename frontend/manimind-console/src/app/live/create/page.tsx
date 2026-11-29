'use client';

import { useState } from 'react';
import { FileText, PlusCircle, Upload, X } from 'lucide-react';
import { API_BASE_URL, fetchLiveJson, projectApiPath } from '@/lib/live-api';

const DOC_ROLES = [
  { value: 'raw_material', label: '原始资料' },
  { value: 'focus_points', label: '重点侧重' },
  { value: 'arrangement_guide', label: '编排建议' },
  { value: 'reference', label: '参考资料' },
  { value: 'style_example', label: '风格示例' },
];

const STYLE_PRESETS = ['3b1b', 'veritasium', 'numberphile', 'mathologer'];

type DocEntry = {
  file: File | null;
  role: string;
  title: string;
  consumer_roles: string;
};

export default function CreateProjectPage() {
  const [projectId, setProjectId] = useState('');
  const [title, setTitle] = useState('');
  const [audience, setAudience] = useState('数学本科生');
  const [centralQuestion, setCentralQuestion] = useState('');
  const [communicationGoal, setCommunicationGoal] = useState('');
  const [allowedDepth, setAllowedDepth] = useState('');
  const [defaultExclusions, setDefaultExclusions] = useState('');
  const [styleRefs, setStyleRefs] = useState<string[]>([]);
  const [documents, setDocuments] = useState<DocEntry[]>([
    { file: null, role: 'raw_material', title: '', consumer_roles: '' },
    { file: null, role: 'focus_points', title: '', consumer_roles: '' },
  ]);
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<any>(null);

  function addDocument() {
    setDocuments([...documents, { file: null, role: 'raw_material', title: '', consumer_roles: '' }]);
  }

  function removeDocument(idx: number) {
    setDocuments(documents.filter((_, i) => i !== idx));
  }

  function updateDocument(idx: number, patch: Partial<DocEntry>) {
    setDocuments(documents.map((d, i) => (i === idx ? { ...d, ...patch } : d)));
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!projectId.trim() || !centralQuestion.trim() || !communicationGoal.trim()) return;
    setSubmitting(true);
    setResult(null);

    try {
      for (const doc of documents) {
        if (!doc.file) continue;
        const formData = new FormData();
        formData.append('file', doc.file);
        formData.append('role', doc.role);
        formData.append('title', doc.title || doc.file.name);
        formData.append('consumer_roles', doc.consumer_roles);
        const upload = await fetch(`${API_BASE_URL}${projectApiPath(projectId.trim())}/inputs/upload`, {
          method: 'POST',
          body: formData,
        });
        if (!upload.ok) throw new Error(`上传失败：${doc.file.name}`);
      }

      const data = await fetchLiveJson(`${API_BASE_URL}/api/projects/create`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_id: projectId.trim(),
          title,
          audience,
          style_refs: styleRefs,
          creative_brief: {
            topic: title.trim(),
            central_question: centralQuestion.trim(),
            communication_goal: communicationGoal.trim(),
            allowed_depth: allowedDepth.split('\n').map((line) => line.trim()).filter(Boolean),
            default_exclusions: defaultExclusions.split('\n').map((line) => line.trim()).filter(Boolean),
          },
          segments: [],
        }),
      });
      setResult(data);
    } catch (err: any) {
      setResult({ error: err.message });
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-white">新建项目</h1>
        <p className="mt-1 text-sm text-slate-400">先确定视频要回答的问题，再研究资料；你选定叙事路线后才开始写稿。</p>
      </div>

      <form onSubmit={handleSubmit} className="space-y-6">
        <div className="rounded-2xl border border-white/10 bg-white/5 p-6 backdrop-blur">
          <h2 className="text-lg font-semibold text-white">视频创作目标</h2>
          <p className="mt-1 text-sm text-slate-400">例如研究主题是持续同调，视频可以回答“数学家怎样从一堆散点中发现形状？”</p>
          <div className="mt-4 grid gap-4 sm:grid-cols-2">
            <div>
              <label htmlFor="central-question" className="block text-sm text-slate-300">本期要回答的核心问题</label>
              <textarea id="central-question" value={centralQuestion} onChange={(event) => setCentralQuestion(event.target.value)} required
                className="mt-1 w-full rounded-xl border border-white/10 bg-white/5 px-4 py-2.5 text-white" />
            </div>
            <div>
              <label htmlFor="communication-goal" className="block text-sm text-slate-300">希望观众看完后理解什么</label>
              <textarea id="communication-goal" value={communicationGoal} onChange={(event) => setCommunicationGoal(event.target.value)} required
                className="mt-1 w-full rounded-xl border border-white/10 bg-white/5 px-4 py-2.5 text-white" />
            </div>
            <div>
              <label htmlFor="allowed-depth" className="block text-sm text-slate-300">允许深入的内容（可选，每行一项）</label>
              <textarea id="allowed-depth" value={allowedDepth} onChange={(event) => setAllowedDepth(event.target.value)}
                className="mt-1 w-full rounded-xl border border-white/10 bg-white/5 px-4 py-2.5 text-white" />
            </div>
            <div>
              <label htmlFor="default-exclusions" className="block text-sm text-slate-300">本期默认不展开的内容（可选，每行一项）</label>
              <textarea id="default-exclusions" value={defaultExclusions} onChange={(event) => setDefaultExclusions(event.target.value)}
                className="mt-1 w-full rounded-xl border border-white/10 bg-white/5 px-4 py-2.5 text-white" />
            </div>
          </div>
        </div>

        <div className="rounded-2xl border border-white/10 bg-white/5 p-6 backdrop-blur">
          <h2 className="text-lg font-semibold text-white">基本信息</h2>
          <div className="mt-4 grid gap-4 sm:grid-cols-2">
            <div>
              <label className="block text-sm text-slate-300">项目 ID</label>
              <input
                type="text"
                value={projectId}
                onChange={(e) => setProjectId(e.target.value)}
                placeholder="cauchy-backward-induction"
                className="mt-1 w-full rounded-xl border border-white/10 bg-white/5 px-4 py-2.5 text-white placeholder:text-slate-500 focus:border-indigo-500 focus:outline-none"
                required
              />
            </div>
            <div>
              <label className="block text-sm text-slate-300">项目标题</label>
              <input
                type="text"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="柯西的反向归纳法"
                className="mt-1 w-full rounded-xl border border-white/10 bg-white/5 px-4 py-2.5 text-white placeholder:text-slate-500 focus:border-indigo-500 focus:outline-none"
              />
            </div>
            <div>
              <label className="block text-sm text-slate-300">目标受众</label>
              <input
                type="text"
                value={audience}
                onChange={(e) => setAudience(e.target.value)}
                className="mt-1 w-full rounded-xl border border-white/10 bg-white/5 px-4 py-2.5 text-white placeholder:text-slate-500 focus:border-indigo-500 focus:outline-none"
              />
            </div>
            <div>
              <label className="block text-sm text-slate-300">风格参考</label>
              <div className="mt-1 flex flex-wrap gap-2">
                {STYLE_PRESETS.map((s) => (
                  <button
                    key={s}
                    type="button"
                    onClick={() =>
                      setStyleRefs((prev) =>
                        prev.includes(s) ? prev.filter((x) => x !== s) : [...prev, s]
                      )
                    }
                    className={`rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                      styleRefs.includes(s)
                        ? 'bg-indigo-600 text-white'
                        : 'border border-white/10 bg-white/5 text-slate-300 hover:bg-white/10'
                    }`}
                  >
                    {s}
                  </button>
                ))}
              </div>
            </div>
          </div>
        </div>

        <div className="rounded-2xl border border-white/10 bg-white/5 p-6 backdrop-blur">
          <div className="flex items-center justify-between">
            <h2 className="text-lg font-semibold text-white">输入文档</h2>
            <button
              type="button"
              onClick={addDocument}
              className="flex items-center gap-1.5 rounded-xl bg-indigo-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-indigo-500"
            >
              <PlusCircle className="h-4 w-4" />
              添加文档
            </button>
          </div>

          {documents.length === 0 && (
            <div className="mt-4 flex flex-col items-center justify-center rounded-xl border-2 border-dashed border-white/10 py-12 text-slate-400">
              <Upload className="h-8 w-8" />
              <p className="mt-2 text-sm">点击"添加文档"上传原始资料、重点侧重或编排建议</p>
            </div>
          )}

          <div className="mt-4 space-y-3">
            <p className="text-sm text-slate-400">上传多份原始资料，以及说明重点、取舍与制作要求的笔记。笔记中的重点会用于写稿和审核。</p>
            {documents.map((doc, idx) => (
              <div key={idx} className="flex items-start gap-3 rounded-xl border border-white/10 bg-white/3 p-4">
                <FileText className="mt-1 h-5 w-5 shrink-0 text-slate-400" />
                <div className="flex-1 space-y-2">
                  <input
                    type="file"
                    accept=".pdf,.md,.txt,.markdown,.text"
                    onChange={(e) => updateDocument(idx, { file: e.target.files?.[0] || null })}
                    className="text-sm text-slate-300 file:mr-3 file:rounded-lg file:border-0 file:bg-indigo-600 file:px-3 file:py-1 file:text-sm file:text-white"
                  />
                  <div className="flex gap-2">
                    <select
                      value={doc.role}
                      onChange={(e) => updateDocument(idx, { role: e.target.value })}
                      className="rounded-lg border border-white/10 bg-white/5 px-3 py-1.5 text-sm text-white"
                    >
                      {DOC_ROLES.map((r) => (
                        <option key={r.value} value={r.value} className="bg-slate-800">
                          {r.label}
                        </option>
                      ))}
                    </select>
                    <input
                      type="text"
                      placeholder="标题（可选）"
                      value={doc.title}
                      onChange={(e) => updateDocument(idx, { title: e.target.value })}
                      className="flex-1 rounded-lg border border-white/10 bg-white/5 px-3 py-1.5 text-sm text-white placeholder:text-slate-500"
                    />
                  </div>
                  <input
                    type="text"
                    placeholder="消费角色（逗号分隔，如 planner,coordinator）"
                    value={doc.consumer_roles}
                    onChange={(e) => updateDocument(idx, { consumer_roles: e.target.value })}
                    className="w-full rounded-lg border border-white/10 bg-white/5 px-3 py-1.5 text-sm text-white placeholder:text-slate-500"
                  />
                </div>
                <button type="button" onClick={() => removeDocument(idx)} className="text-slate-400 hover:text-red-400">
                  <X className="h-4 w-4" />
                </button>
              </div>
            ))}
          </div>
        </div>

        <button
          type="submit"
          disabled={submitting || !projectId.trim() || !centralQuestion.trim() || !communicationGoal.trim()}
          className="w-full rounded-2xl bg-gradient-to-r from-indigo-600 to-purple-600 px-6 py-3 text-base font-semibold text-white shadow-lg transition hover:from-indigo-500 hover:to-purple-500 disabled:opacity-50"
        >
          {submitting ? '创建中...' : '创建项目'}
        </button>
      </form>

      {result && (
        <div className="rounded-2xl border border-white/10 bg-white/5 p-6">
          <h3 className="text-sm font-semibold text-slate-300">创建结果</h3>
          <pre className="mt-2 overflow-auto rounded-xl bg-black/30 p-4 text-xs text-slate-300">
            {JSON.stringify(result, null, 2)}
          </pre>
        </div>
      )}
    </div>
  );
}
