// Typed fetch helpers + interfaces mirroring docs/api.md, plus the usePollJob hook.
import { useEffect, useRef, useState } from 'react';
import { rateLimitText, setRateLimitedUntil, setYtBlockedUntil } from './rateLimit';

const BASE = '/api';

/** Thrown when the backend responded with a non-2xx status. */
export class ApiError extends Error {
  status: number;
  detail?: unknown;
  constructor(status: number, message: string, detail?: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
  }
}

/** HTTP 409 code "job_running": another YT-mutating job is already running. */
export class JobRunningError extends ApiError {
  jobId: string;
  kind: string | null;
  constructor(message: string, jobId: string, kind: string | null, detail?: unknown) {
    super(409, message, detail);
    this.name = 'JobRunningError';
    this.jobId = jobId;
    this.kind = kind;
  }
}

/** HTTP 429 with code "spotify_rate_limited"; carries when Spotify can be used again. */
export class RateLimitError extends ApiError {
  retryAt: string | null;
  retryAfterS: number | null;
  constructor(message: string, retryAt: string | null, retryAfterS: number | null, detail?: unknown) {
    super(429, message, detail);
    this.name = 'RateLimitError';
    this.retryAt = retryAt;
    this.retryAfterS = retryAfterS;
  }
}

/** HTTP 503 with code "ytmusic_blocked"; carries when YouTube Music may be tried again. */
export class YtBlockedError extends ApiError {
  retryAt: string | null;
  retryAfterS: number | null;
  constructor(message: string, retryAt: string | null, retryAfterS: number | null, detail?: unknown) {
    super(503, message, detail);
    this.name = 'YtBlockedError';
    this.retryAt = retryAt;
    this.retryAfterS = retryAfterS;
  }
}

/** Thrown when the backend could not be reached at all (process down, wrong port, etc). */
export class NetworkError extends Error {
  constructor(message = 'Cannot reach the backend at 127.0.0.1:8765. Is it running?') {
    super(message);
    this.name = 'NetworkError';
  }
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${BASE}${path}`, {
      headers: { 'Content-Type': 'application/json', ...(options?.headers || {}) },
      ...options,
    });
  } catch {
    throw new NetworkError();
  }

  if (!res.ok) {
    let detail: unknown;
    try {
      detail = await res.json();
    } catch {
      // no JSON body
    }
    let message = `HTTP ${res.status}`;
    if (detail && typeof detail === 'object' && 'detail' in detail) {
      const d = (detail as { detail: unknown }).detail;
      message = typeof d === 'string' ? d : JSON.stringify(d);
    } else if (typeof detail === 'string') {
      message = detail;
    }
    if (res.status === 429 && detail && typeof detail === 'object'
        && (detail as { code?: unknown }).code === 'spotify_rate_limited') {
      const d = detail as { retry_at?: string | null; retry_after_s?: number | null };
      setRateLimitedUntil(d.retry_at ?? null);
      throw new RateLimitError(message, d.retry_at ?? null, d.retry_after_s ?? null, detail);
    }
    if (res.status === 503 && detail && typeof detail === 'object'
        && (detail as { code?: unknown }).code === 'ytmusic_blocked') {
      const d = detail as { retry_at?: string | null; retry_after_s?: number | null };
      setYtBlockedUntil(d.retry_at ?? null);
      throw new YtBlockedError(message, d.retry_at ?? null, d.retry_after_s ?? null, detail);
    }
    if (res.status === 409 && detail && typeof detail === 'object'
        && (detail as { code?: unknown }).code === 'job_running') {
      const d = detail as { job_id?: string; kind?: string };
      throw new JobRunningError(message, d.job_id ?? '', d.kind ?? null, detail);
    }
    throw new ApiError(res.status, message, detail);
  }

  // Cached fallback served while Spotify is rate-limited.
  const limitedUntil = res.headers.get('X-Spotify-Rate-Limited-Until');
  if (limitedUntil) setRateLimitedUntil(limitedUntil);

  if (res.status === 204) return undefined as unknown as T;
  const text = await res.text();
  if (!text) return undefined as unknown as T;
  return JSON.parse(text) as T;
}

const get = <T>(path: string) => request<T>(path);
const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: 'POST', body: body !== undefined ? JSON.stringify(body) : undefined });
const put = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: 'PUT', body: JSON.stringify(body) });
const del = <T>(path: string) => request<T>(path, { method: 'DELETE' });

// ---------------------------------------------------------------------------
// Shapes (mirroring docs/api.md)
// ---------------------------------------------------------------------------

export type Health =
  | 'disconnected' | 'blocked' | 'rate_limited' | 'auth_error' | 'error' | 'ok' | 'unknown';

export interface ServiceHealth {
  health?: Health;
  health_message?: string;
  last_ok_at?: string | null;
  last_error?: { at: string; code: string; message: string } | null;
}

export interface SpotifyStatus extends ServiceHealth {
  connected: boolean;
  user: { id: string; display_name: string } | null;
  client_id_configured: boolean;
  rate_limited_until: string | null;
  rate_limit_message: string | null;
}

export interface YtMusicStatus extends ServiceHealth {
  auth_source?: 'firefox' | 'headers' | null;
  connected: boolean;
  blocked_until?: string | null;
  block_message?: string | null;
}

export interface StatusResponse {
  spotify: SpotifyStatus;
  ytmusic: YtMusicStatus;
}

/** One track in the live import feed (see jobs.track_event on the backend). */
export interface TrackEvent {
  phase: 'checking' | 'result';
  position: number;
  n: number;
  total: number;
  spotify_title: string;
  spotify_artists: string[];
  playlist_id?: string;
  playlist_name?: string;
  outcome?: 'matched' | 'needs_review' | 'not_found' | 'dismissed';
  status?: string;
  reason?: string | null;
  reused?: boolean;
  rescored?: boolean;
  youtube_title?: string | null;
  youtube_artists?: string[];
  video_id?: string | null;
}

export interface JobProgress {
  done: number;
  total: number;
  message: string;
  step?: { message: string; done: number | null; total: number | null; at: string } | null;
  current?: TrackEvent | null;
  recent?: TrackEvent[];
  counts?: Partial<Record<'matched' | 'needs_review' | 'not_found', number>>;
}

export interface Job<T = unknown> {
  id: string;
  kind: string;
  status: 'running' | 'done' | 'failed';
  progress: JobProgress | null;
  result: T | null;
  error: string | null;
  error_code?: string | null;
  retry_at?: string | null;
}

export interface RepairEntry {
  spotify_playlist_id: string;
  spotify_name: string;
  yt_playlist_id: string;
  yt_title: string | null;
  yt_track_count: number;
  reason: string;
  source?: string;
}

export interface RepairPlan {
  link: RepairEntry[];
  delete_duplicate: RepairEntry[];
  review: RepairEntry[];
}

export interface RepairResult extends RepairPlan {
  linked: RepairEntry[];
  deleted: RepairEntry[];
  errors: (RepairEntry & { action: string; error: string })[];
}

/** Kinds that mutate YouTube Music; the backend allows only one at a time. */
export const EXCLUSIVE_JOB_KINDS = [
  'import.all', 'import.execute', 'import.resume.execute', 'ytmusic_wipe', 'correct.apply', 'import.repair',
];

/** Show a start error; when it is a 409 for the same kind of job, reattach to the running one. */
export function handleStartError(e: unknown, kind: string, attach: (jobId: string) => void,
  show: (message: string) => void): void {
  show(errorMessage(e));
  if (e instanceof JobRunningError && e.kind === kind && e.jobId) attach(e.jobId);
}

/** Running jobs (newest first), fetched on mount and re-polled slowly while any is active. */
export function useActiveJobs(): { active: Job[]; refresh: () => void } {
  const [active, setActive] = useState<Job[]>([]);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    api.getActiveJobs().then((jobs) => {
      if (cancelled) return;
      setActive(jobs);
      if (jobs.length > 0) timer = setTimeout(() => setTick((t) => t + 1), 3000);
    }).catch(() => { /* backend unreachable: pages show their own errors */ });
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [tick]);
  return { active, refresh: () => setTick((t) => t + 1) };
}

export interface SpotifyPlaylist {
  id: string;
  name: string;
  description: string | null;
  track_count: number;
  owner: string;
  owner_id?: string | null;
  /** false = created by someone else; true when unknown. */
  owned?: boolean;
}

export interface YtPlaylist {
  id: string;
  name: string;
  description: string | null;
  track_count: number;
  owner: string;
}

export interface PlaylistLink {
  spotify_playlist_id: string;
  yt_playlist_id: string;
  spotify_name: string;
  yt_title: string;
  spotify_track_count: number;
  yt_track_count: number;
  created_at: string;
  last_verified_at: string | null;
  last_run_id: string | null;
  unresolved_count: number;
}

/** Classifications produced by the matching engine (docs/matching-rules.md). */
export type Classification =
  | 'verified'
  | 'strong_match'
  | 'mismatch'
  | 'unverified'
  | 'missing'
  | 'extra'
  | 'duplicate_extra'
  | 'ambiguous'
  | 'corrected'
  | 'dismissed';

export interface Candidate {
  video_id: string;
  title: string;
  artists: string[];
  album: string | null;
  duration_ms: number | null;
  classification: Classification;
  reason: string;
  kind?: 'song' | 'video' | 'album_track' | 'pasted';
  video_type?: 'song' | 'video';
}

export interface ProposedMatch {
  video_id: string;
  title: string;
  artists: string[];
  duration_ms: number | null;
}

export interface TrackMapping {
  id: string;
  position: number;
  spotify_track_id: string;
  spotify_title: string;
  spotify_artists: string[];
  spotify_album: string | null;
  spotify_duration_ms: number | null;
  spotify_isrc: string | null;
  status: Classification;
  match_method: string | null;
  reason: string;
  proposed: ProposedMatch | null;
  /** Proposed (e.g. approved) but not yet added to YouTube Music. */
  queued: boolean;
  candidates: Candidate[];
}

export interface ImportSummary {
  total: number;
  [status: string]: number;
}

export interface ImportPreview {
  playlist: SpotifyPlaylist;
  mappings: TrackMapping[];
  summary: ImportSummary;
}

/** A track that was added to YouTube Music, with what it was matched to. */
export interface MatchedTrack {
  position: number;
  spotify_title: string;
  spotify_artists: string[];
  youtube_title: string | null;
  youtube_artists: string[];
  video_id: string | null;
  status: string;
  reason: string | null;
}

export interface NotAddedTrack {
  position: number;
  spotify_title: string | null;
  reason: string;
}

export interface ImportExecuteResult {
  yt_playlist_id: string;
  added: number;
  skipped: { position: number; spotify_title: string; reason: string }[];
  matched?: MatchedTrack[];
}

export type ImportStatus = 'imported' | 'partial' | 'not_imported';

export interface ImportOverviewRow {
  spotify: SpotifyPlaylist;
  yt: { id: string; title: string; track_count: number | null } | null;
  status: ImportStatus;
  reason: string;
  linked: boolean;
  ambiguous_yt_ids: string[];
  prepared: boolean;
  unmatched_count: number | null;
  dismissed_count?: number | null;
  last_verified_at: string | null;
}

export interface RateLimitWarning {
  detail: string;
  code: 'spotify_rate_limited' | 'ytmusic_blocked';
  retry_after_s: number | null;
  retry_at: string | null;
}

export interface ImportOverviewResponse {
  rows: ImportOverviewRow[];
  /** Set when Spotify was rate-limited and the rows come from the local cache. */
  warning: RateLimitWarning | null;
  /** Every warning (Spotify rate limit and/or YouTube Music block). */
  warnings?: RateLimitWarning[];
}

export interface ImportOverviewDetail extends ImportOverviewRow {
  mappings: TrackMapping[];
  yt_items?: { title: string | null; artists: string[]; duration_ms: number | null; position: number }[];
}

export interface ImportAllResult {
  imported: {
    spotify_playlist_id: string;
    name: string;
    yt_playlist_id: string;
    added: number;
    skipped_count: number;
    matched?: MatchedTrack[];
    not_added?: NotAddedTrack[];
  }[];
  failed: { spotify_playlist_id: string; name: string; error: string }[];
  skipped: { spotify_playlist_id: string; name: string; reason: string }[];
  resumed?: {
    spotify_playlist_id: string;
    name: string;
    added: number;
    failed_count: number;
    unmatched_count: number;
    needs_correct_count: number;
    matched?: MatchedTrack[];
    not_added?: NotAddedTrack[];
  }[];
  stopped?: {
    reason: 'spotify_rate_limited' | 'ytmusic_blocked' | 'cancelled' | string;
    message: string;
    retry_after_s: number | null;
    retry_at?: string | null;
  };
  remaining?: { spotify_playlist_id: string; name: string }[];
}

export interface ResumePlan {
  spotify_playlist_id: string;
  yt_playlist_id: string;
  present: number;
  needs_correct: { position: number; spotify_title: string | null; classification: string; reason: string }[];
  to_add: TrackMapping[];
  unmatched: TrackMapping[];
}

export interface ResumeResult {
  added: { position: number; spotify_title: string; video_id: string }[];
  failed: { position: number; spotify_title: string | null; error: string; state: string }[];
  skipped: { position: number; spotify_title: string | null; reason: string }[];
  matched?: MatchedTrack[];
}

export interface TrackMeta {
  title: string;
  artists: string[];
  album?: string | null;
  duration_ms: number | null;
  isrc?: string | null;
  video_id?: string;
  set_video_id?: string;
}

export interface VerifyResultRow {
  idx: number;
  spotify_position: number | null;
  yt_position: number | null;
  classification: Classification;
  reason: string;
  data: {
    spotify: TrackMeta | null;
    youtube: TrackMeta | null;
    duration_delta_ms: number | null;
  };
}

export interface VerifySummary {
  total: number;
  verified: number;
  strong_match: number;
  mismatch: number;
  unverified: number;
  missing: number;
  extra: number;
  duplicate_extra: number;
  dismissed?: number;
}

export interface VerifyRun {
  id: string;
  spotify_playlist_id: string;
  yt_playlist_id: string;
  started_at: string;
  finished_at: string | null;
  summary: VerifySummary;
}

export interface VerifyReport {
  run?: VerifyRun;
  results: VerifyResultRow[];
  summary: VerifySummary;
}

export interface CorrectIssue extends VerifyResultRow {
  candidates?: Candidate[];
  prior_corrections?: unknown[];
}

export interface CorrectApplyResult {
  applied: Array<{ idx: number; video_id?: string; [key: string]: unknown }>;
  failed: Array<{ idx: number; error: string; state: string }>;
}

export interface CorrectionLogRow {
  id?: string | number;
  yt_playlist_id?: string;
  status: string;
  old_video_id?: string | null;
  new_video_id?: string | null;
  created_at?: string;
  timestamp?: string;
  error?: string | null;
}

export interface OperationLogRow {
  id?: string | number;
  ts?: string;
  timestamp?: string;
  operation: string;
  detail: unknown;
}

export interface HistoryResponse {
  operations: OperationLogRow[];
  corrections: CorrectionLogRow[];
}

export type WipeMode = 'delete' | 'clear';

export interface WipeResult {
  done: { id: string; title: string; mode: WipeMode; removed?: number }[];
  failed: { id: string; title: string; error: string }[];
}

export interface Settings {
  duration_tolerance_ms: number;
  search_limit: number;
}

// ---------------------------------------------------------------------------
// Endpoints
// ---------------------------------------------------------------------------

export const api = {
  getStatus: () => get<StatusResponse>('/status'),

  spotifyLogin: () => get<{ auth_url: string }>('/auth/spotify/login'),
  spotifyDisconnect: () => post<{ ok: boolean }>('/auth/spotify/disconnect'),
  ytmusicSetup: (headers_raw: string) => post<{ ok: boolean }>('/auth/ytmusic/setup', { headers_raw }),
  ytmusicFirefox: () => post<{ ok: boolean }>('/auth/ytmusic/firefox'),
  ytmusicDisconnect: () => post<{ ok: boolean }>('/auth/ytmusic/disconnect'),

  getSpotifyPlaylists: () => get<SpotifyPlaylist[]>('/spotify/playlists'),
  getYtPlaylists: () => get<YtPlaylist[]>('/ytmusic/playlists'),

  getLinks: () => get<PlaylistLink[]>('/links'),
  createLink: (spotify_playlist_id: string, yt_playlist_id: string) =>
    post<{ ok: boolean }>('/links', { spotify_playlist_id, yt_playlist_id }),
  deleteLink: (spotify_playlist_id: string) =>
    del<{ ok: boolean }>(`/links/${encodeURIComponent(spotify_playlist_id)}`),

  /** Starts a wipe job; poll it with usePollJob<WipeResult>. */
  wipeYtPlaylists: (yt_playlist_ids: string[], mode: WipeMode, confirm: string) =>
    post<{ job_id: string }>('/ytmusic/wipe', { yt_playlist_ids, mode, confirm }),

  importPrepare: (spotify_playlist_id: string) =>
    post<{ job_id: string }>('/import/prepare', { spotify_playlist_id }),
  getImportPreview: (spotify_playlist_id: string) =>
    get<ImportPreview>(`/import/preview/${encodeURIComponent(spotify_playlist_id)}`),
  importSelect: (mapping_id: string, video_id: string | null) =>
    post<TrackMapping>('/import/select', { mapping_id, video_id }),
  candidateFromUrl: (mapping_id: string, url: string) =>
    post<{ mapping: TrackMapping; candidate: Candidate }>('/import/candidate-from-url', { mapping_id, url }),
  dismissTrack: (mapping_id: string, dismissed: boolean) =>
    post<TrackMapping>('/import/dismiss', { mapping_id, dismissed }),
  /** Approve + schedule a background add (playlist must already exist on YT Music). */
  reviewApprove: (mapping_id: string, video_id: string) =>
    post<ReviewApproveResult>('/import/review/approve', { mapping_id, video_id }),
  getReviewAddStatus: (spotify_playlist_id: string) =>
    get<ReviewAddStatus>(`/import/review/add-status/${encodeURIComponent(spotify_playlist_id)}`),
  reviewResume: (spotify_playlist_id: string) =>
    post<{ add: string }>(`/import/review/resume/${encodeURIComponent(spotify_playlist_id)}`),
  importExecute: (spotify_playlist_id: string, title?: string, description?: string) =>
    post<{ job_id: string }>('/import/execute', { spotify_playlist_id, title, description }),

  getImportOverview: async () => {
    const raw = await get<ImportOverviewResponse | ImportOverviewRow[]>('/import/overview');
    const res: ImportOverviewResponse = Array.isArray(raw)
      ? { rows: raw, warning: null }
      : { rows: raw?.rows ?? [], warning: raw?.warning ?? null };
    for (const w of res.warnings ?? (res.warning ? [res.warning] : [])) {
      if (w.code === 'ytmusic_blocked') setYtBlockedUntil(w.retry_at);
      else setRateLimitedUntil(w.retry_at);
    }
    return res;
  },
  getImportOverviewDetail: (spotify_playlist_id: string) =>
    get<ImportOverviewDetail>(`/import/overview/${encodeURIComponent(spotify_playlist_id)}`),
  /** Forget the stored YouTube Music block (after completing the browser check). */
  checkYtMusic: () => post<YtMusicStatus>('/ytmusic/check'),
  checkSpotify: () => post<SpotifyStatus>('/spotify/check'),
  clearYtBlock: () => post<{ ok: boolean }>('/ytmusic/clear-block'),
  getActiveJobs: () => get<Job[]>('/jobs?active=1'),
  /** Dry run: classify interrupted-import orphans (read-only on YT). */
  importRepairPlan: () => post<RepairPlan>('/import/repair', { apply: false }),
  /** Apply: starts an exclusive job; poll it with usePollJob<RepairResult>. */
  importRepairApply: () => post<{ job_id: string }>('/import/repair', { apply: true }),
  importAll: (include_partial = false, include_others = false, spotify_playlist_ids?: string[]) =>
    post<{ job_id: string }>('/import/all', { include_partial, include_others, spotify_playlist_ids }),
  cancelJob: (job_id: string) => post<{ ok: boolean }>(`/jobs/${encodeURIComponent(job_id)}/cancel`),
  resumePrepare: (spotify_playlist_id: string) =>
    post<{ job_id: string }>('/import/resume/prepare', { spotify_playlist_id }),
  getResumePlan: (spotify_playlist_id: string) =>
    get<ResumePlan>(`/import/resume/plan/${encodeURIComponent(spotify_playlist_id)}`),
  resumeExecute: (spotify_playlist_id: string, positions: number[] | null = null) =>
    post<{ job_id: string }>('/import/resume/execute', { spotify_playlist_id, positions }),

  verify: (spotify_playlist_id: string, yt_playlist_id: string) =>
    post<{ job_id: string }>('/verify', { spotify_playlist_id, yt_playlist_id }),
  getVerifyRuns: (spotify_playlist_id: string) =>
    get<VerifyRun[]>(`/verify/runs?spotify_playlist_id=${encodeURIComponent(spotify_playlist_id)}`),
  getVerifyRun: (run_id: string) =>
    get<{ run: VerifyRun; results: VerifyResultRow[]; summary: VerifySummary }>(
      `/verify/runs/${encodeURIComponent(run_id)}`,
    ),

  getCorrectIssues: (run_id: string) => get<CorrectIssue[]>(`/correct/${encodeURIComponent(run_id)}/issues`),
  correctSearch: (run_id: string, idx: number) =>
    post<{ candidates: Candidate[] }>('/correct/search', { run_id, idx }),
  correctCandidateFromUrl: (run_id: string, idx: number, url: string) =>
    post<{ candidate: Candidate }>('/correct/candidate-from-url', { run_id, idx, url }),
  correctApply: (run_id: string, items: { idx: number; video_id: string }[]) =>
    post<{ job_id: string }>('/correct/apply', { run_id, items }),
  getCorrectHistory: (yt_playlist_id: string) =>
    get<CorrectionLogRow[]>(`/correct/history?yt_playlist_id=${encodeURIComponent(yt_playlist_id)}`),

  getHistory: () => get<HistoryResponse>('/history'),

  getSettings: () => get<Settings>('/settings'),
  putSettings: (s: Settings) => put<Settings>('/settings', s),

  getJob: <T = unknown>(job_id: string) => get<Job<T>>(`/jobs/${encodeURIComponent(job_id)}`),
};

// ---------------------------------------------------------------------------
// usePollJob — polls GET /api/jobs/{id} every 1500ms until done/failed.
// ---------------------------------------------------------------------------

export interface UsePollJobResult<T> {
  job: Job<T> | null;
  error: string | null;
  running: boolean;
  done: boolean;
  failed: boolean;
}

export function usePollJob<T = unknown>(jobId: string | null, intervalMs = 1500): UsePollJobResult<T> {
  const [job, setJob] = useState<Job<T> | null>(null);
  const [error, setError] = useState<string | null>(null);
  const jobIdRef = useRef<string | null>(null);

  useEffect(() => {
    jobIdRef.current = jobId;
    setJob(null);
    setError(null);
    if (!jobId) return;

    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const poll = async () => {
      try {
        const j = await api.getJob<T>(jobId);
        if (cancelled || jobIdRef.current !== jobId) return;
        setJob(j);
        if (j.status === 'failed' && j.error_code === 'spotify_rate_limited') setRateLimitedUntil(j.retry_at);
        if (j.status === 'failed' && j.error_code === 'ytmusic_blocked') setYtBlockedUntil(j.retry_at);
        // A job that stopped part-way because of a block reports it in its result.
        const stoppedBy = (j.result as { stopped?: { reason?: string; retry_at?: string | null } } | null)?.stopped;
        if (j.status === 'done' && stoppedBy?.reason === 'ytmusic_blocked') setYtBlockedUntil(stoppedBy.retry_at);
        if (j.status === 'running') {
          timer = setTimeout(poll, intervalMs);
        }
      } catch (e) {
        if (cancelled || jobIdRef.current !== jobId) return;
        setError(e instanceof Error ? e.message : 'Failed to poll job status');
      }
    };

    poll();

    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [jobId, intervalMs]);

  return {
    job,
    error,
    running: job?.status === 'running' || (!!jobId && !job && !error),
    done: job?.status === 'done',
    failed: job?.status === 'failed' || !!error,
  };
}

export function errorMessage(e: unknown): string {
  if (e instanceof RateLimitError && e.retryAt) {
    return `Spotify is rate-limiting this app \u2014 ${rateLimitText(e.retryAt)}.`;
  }
  if (e instanceof YtBlockedError && e.retryAt) {
    return `YouTube Music is temporarily blocking requests \u2014 ${rateLimitText(e.retryAt)}.`;
  }
  if (e instanceof Error) return e.message;
  return String(e);
}

export interface ReviewApproveResult {
  mapping: TrackMapping;
  add: 'scheduled' | 'queued_until_import' | 'blocked_by_job';
  queue_length?: number;
  kind?: string;
  message?: string;
}

export interface ReviewAddStatus {
  running: boolean;
  job_id: string | null;
  queued: number[];
  pending: number[];
  pending_count?: number;
  added: { position: number; spotify_title: string; video_id: string }[];
  failed: { position: number; spotify_title: string; error: string }[];
  skipped: { position: number; spotify_title: string | null; reason: string }[];
  stopped: { reason: string; message: string } | null;
  blocked: { kind: string; job_id: string; message: string } | null;
}
