export const DEFAULT_PROJECT_ID = process.env.NEXT_PUBLIC_MANIMIND_PROJECT_ID || 'max-function-review-demo';
export const DEFAULT_SESSION_ID = 'manual-session';

// Browser requests use the same-origin rewrite unless a public API URL is configured.
export const API_BASE_URL = (process.env.NEXT_PUBLIC_MANIMIND_API_BASE_URL || '').replace(/\/+$/, '');
export const SERVER_API_BASE_URL = (process.env.NEXT_PUBLIC_MANIMIND_API_BASE_URL ||
  process.env.MANIMIND_API_BASE_URL || 'http://127.0.0.1:8000').replace(/\/+$/, '');

export type LiveSearchParams = Record<string, string | string[] | undefined>;

export function liveSelection(params: LiveSearchParams = {}) {
  const first = (value: string | string[] | undefined) => Array.isArray(value) ? value[0] : value;
  return {
    projectId: first(params.project_id)?.trim() || DEFAULT_PROJECT_ID,
    sessionId: first(params.session_id)?.trim() || DEFAULT_SESSION_ID
  };
}

export function liveHref(path: string, projectId: string, sessionId: string): string {
  return `${path}?${new URLSearchParams({ project_id: projectId, session_id: sessionId })}`;
}

export function projectApiPath(projectId: string): string {
  return `/api/projects/${encodeURIComponent(projectId)}`;
}

export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
    this.name = 'ApiError';
  }
}

export async function fetchLiveJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, { cache: 'no-store', ...init });
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = body?.detail ?? body?.error;
    throw new ApiError(response.status,
      typeof detail === 'string' ? detail : detail ? JSON.stringify(detail) : `请求失败 (${response.status})`);
  }
  if (body === null) throw new Error('接口未返回 JSON 数据');
  return body as T;
}

export function outputUrl(file: string, projectId: string): string {
  const normalized = file.replace(/\\/g, '/');
  const marker = `outputs/${projectId}/`;
  const index = normalized.indexOf(marker);
  if (index < 0) return '';
  const parts = normalized.slice(index + 'outputs/'.length).split('/');
  if (parts.some(part => part === '.' || part === '..')) return '';
  return `${API_BASE_URL}/outputs/${parts.map(encodeURIComponent).join('/')}`;
}
