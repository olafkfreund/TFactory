/**
 * Typed API client for the TFactory portal backend endpoints
 * (Task 9 / #10).
 *
 * Endpoints covered:
 *   GET /api/tfactory/tasks                         — list
 *   GET /api/tfactory/tasks/{spec_id}                — detail
 *   GET /api/tfactory/tasks/{spec_id}/verdicts.json
 *   GET /api/tfactory/tasks/{spec_id}/triage-report.json
 *   GET /api/tfactory/tasks/{spec_id}/triage-report.md
 *   GET /api/tfactory/tasks/{spec_id}/test-plan.json
 *   GET /api/tfactory/tasks/{spec_id}/pr-comment-body.md
 *
 * Auth: uses ``getAuthHeaders`` from ./auth so the existing token
 * management flows in transparently. Tests inject a custom fetch
 * via the ``fetchFn`` option.
 */

import { getAuthHeaders } from './auth';

const API_BASE = (import.meta.env?.VITE_API_BASE_URL as string | undefined) ?? '/api';
const TFACTORY_PREFIX = `${API_BASE}/tfactory/tasks`;

// ─── Response shapes (mirror apps/web-server/server/routes/tfactory_tasks.py)

export interface TFactoryTaskSummary {
  task_id: string;
  project_id: string;
  spec_id: string;
  status: string | null;
  phase: string | null;
  updated_at: string;
  dismissed?: boolean;
  /** Envelope outcome derived by the server (#1706); absent on older servers and non-terminal tasks. */
  outcome?: string | null;
}

export interface TFactoryTaskSelection { projectId: string; specId: string }

export interface TFactoryTaskListResponse {
  tasks: TFactoryTaskSummary[];
  count: number;
}

export interface TFactoryArtefactMeta {
  path: string;
  exists: boolean;
  /** Present for media artefacts (screenshots/videos): the file names under path. */
  files?: string[];
}

export type TFactoryArtefactKey =
  | 'test_plan'
  | 'verdicts'
  | 'triage_report_json'
  | 'triage_report_md'
  | 'pr_comment_body'
  | 'ac_fidelity_json'
  | 'ac_fidelity_md'
  | 'screenshots'
  | 'videos';

export interface TFactoryTaskDetail {
  task_id: string;
  project_id: string;
  spec_id: string;
  status_json: Record<string, unknown>;
  /** Envelope outcome derived by the server (#1706); absent on older servers and non-terminal tasks. */
  outcome?: string | null;
  artefacts: Record<TFactoryArtefactKey, TFactoryArtefactMeta>;
}

// ─── Evidence shapes ──────────────────────────────────────────────────

/** Map of artifact key → URL or list of URLs, as returned by the layout helper. */
export type EvidenceUrls = Record<string, string | string[]>;

// Subset of the verdicts.json schema the frontend actually reads. The
// full schema is the Evaluator's contract from Task 7 commit 5.
export interface TFactoryVerdict {
  test_id: string;
  test_file: string;
  verdict: 'accept' | 'reject' | 'flag';
  reasons: string[];
  signals_summary?: {
    coverage_delta_pct?: number;
    coverage_new_lines?: number;
    stability?: string;
    mutation?: string;
    lint_promotion?: string;
  };
  semantic_relevance?: 'high' | 'medium' | 'low';
  semantic_notes?: string;
  /** Evidence artifact URLs — populated by Task 16 evidence capture. */
  evidence_urls?: EvidenceUrls;
}

export interface TFactoryVerdictsDocument {
  evaluator_version: string;
  mode: string;
  generated_at: string;
  verdicts: TFactoryVerdict[];
}

// ─── Error shape ──────────────────────────────────────────────────────

export class TFactoryApiError extends Error {
  readonly status: number;
  readonly endpoint: string;
  constructor(status: number, endpoint: string, message: string) {
    super(message);
    this.name = 'TFactoryApiError';
    this.status = status;
    this.endpoint = endpoint;
  }
}

// ─── Internal helpers ─────────────────────────────────────────────────

type FetchLike = typeof fetch;

interface FetchOptions {
  signal?: AbortSignal;
  fetchFn?: FetchLike;
  projectId?: string;
}

const scoped = (endpoint: string, projectId?: string): string =>
  projectId ? `${endpoint}${endpoint.includes('?') ? '&' : '?'}project_id=${encodeURIComponent(projectId)}` : endpoint;

async function _request<T>(
  endpoint: string,
  parse: 'json' | 'text',
  options: FetchOptions = {},
): Promise<T> {
  const { signal, fetchFn = fetch, projectId } = options;
  endpoint = scoped(endpoint, projectId);
  const response = await fetchFn(endpoint, {
    method: 'GET',
    headers: { ...getAuthHeaders() },
    signal,
  });

  if (!response.ok) {
    let detail = '';
    try {
      // Try parsing the body as JSON to extract FastAPI's { detail }
      const data = (await response.json()) as unknown;
      if (data && typeof data === 'object' && 'detail' in data) {
        const d = (data as Record<string, unknown>).detail;
        if (typeof d === 'string') detail = d;
      }
    } catch {
      // Body wasn't JSON — fall through with empty detail
    }
    throw new TFactoryApiError(
      response.status,
      endpoint,
      detail || `${response.status} ${response.statusText}`,
    );
  }

  if (parse === 'json') {
    return (await response.json()) as T;
  }
  return (await response.text()) as unknown as T;
}

async function _post<T>(endpoint: string, body: unknown, options: FetchOptions = {}): Promise<T> {
  const { signal, fetchFn = fetch, projectId } = options;
  endpoint = scoped(endpoint, projectId);
  const response = await fetchFn(endpoint, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
    body: JSON.stringify(body),
    signal,
  });
  if (!response.ok) {
    let detail = '';
    try {
      const data = (await response.json()) as unknown;
      if (data && typeof data === 'object' && 'detail' in data) {
        const d = (data as Record<string, unknown>).detail;
        if (typeof d === 'string') detail = d;
      }
    } catch { /* non-JSON body */ }
    throw new TFactoryApiError(response.status, endpoint, detail || `${response.status} ${response.statusText}`);
  }
  return (await response.json()) as T;
}

/** DELETE /api/tasks/{project_id}:{spec_id} — refused (409) while the run is live. */
export async function deleteSpec(
  projectId: string, specId: string, options: FetchOptions = {},
): Promise<void> {
  _validateSpecId(specId);
  const { fetchFn = fetch } = options;
  const endpoint = `${API_BASE}/tasks/${encodeURIComponent(projectId)}:${specId}`;
  const response = await fetchFn(endpoint, { method: 'DELETE', headers: { ...getAuthHeaders() } });
  if (response.ok) return;
  const data = (await response.json().catch(() => null)) as { detail?: unknown } | null;
  const detail = typeof data?.detail === 'string' ? data.detail : `${response.status} ${response.statusText}`;
  throw new TFactoryApiError(response.status, endpoint, detail);
}

// ─── Spec ingestion (WS2 — run TFactory without an AIFactory branch) ───

export interface SpecIngestRequest {
  project_id: string;
  spec_id: string;
  spec_text: string;
  /** Optional format hint; auto-detected from content when omitted. */
  format?: 'markdown' | 'gherkin' | 'ears';
  /** Repo-relative files/modules under test (target-mode; no branch diff). */
  target_paths?: string[];
}

export interface SpecIngestResult {
  task_id: string;
  project_id: string;
  spec_dir: string;
  source_format: string;
  ac_count: number;
  planner_scheduled: boolean;
  warnings: string[];
}

/**
 * POST /api/specs/ingest — create a TFactory task from a raw acceptance-criteria
 * spec (markdown / Gherkin / EARS) without an AIFactory branch. Throws
 * {@link TFactoryApiError} on a non-2xx (400 unparseable, 404 unknown project,
 * 409 spec_id collision).
 */
export async function ingestSpec(
  body: SpecIngestRequest,
  options: FetchOptions = {},
): Promise<SpecIngestResult> {
  return _post<SpecIngestResult>('/api/specs/ingest', body, options);
}

// ─── Merge / dismiss (the human review gate) ──────────────────────────

export interface MergeRequest {
  dry_run?: boolean;
  target_branch?: string | null;
  include_flagged?: boolean;
}

export interface MergeResult {
  ok: boolean;
  dry_run: boolean;
  branch: string;
  files: string[];
  committed_paths: string[];
  commit_sha: string;
  argv: string[][];
  error: string;
  pushed: boolean;
  unchanged: boolean;
}

/** POST /{spec_id}/merge — commit accepted tests (dry-run by default). */
export async function mergeAcceptedTests(
  specId: string, body: MergeRequest = {}, options: FetchOptions = {},
): Promise<MergeResult> {
  _validateSpecId(specId);
  return _post<MergeResult>(`${TFACTORY_PREFIX}/${specId}/merge`, { dry_run: true, ...body }, options);
}

/** POST /{spec_id}/dismiss — mark the run dismissed. */
export async function dismissRun(
  specId: string, options: FetchOptions = {},
): Promise<{ ok: boolean; dismissed: boolean; dismissed_at: string }> {
  _validateSpecId(specId);
  return _post(`${TFACTORY_PREFIX}/${specId}/dismiss`, {}, options);
}

export async function rerunTask(
  specId: string, options: FetchOptions = {},
): Promise<{ planner_scheduled: boolean; planner_reason: string | null }> {
  _validateSpecId(specId);
  return _post(`${TFACTORY_PREFIX}/${specId}/rerun`, {}, options);
}

// ─── Spec-id validation (mirrors backend) ─────────────────────────────

const _SPEC_ID_RE = /^[A-Za-z0-9._-]+$/;

function _validateSpecId(specId: string): void {
  if (!specId || !_SPEC_ID_RE.test(specId)) {
    throw new TFactoryApiError(
      400, `(client validation: ${specId})`,
      `invalid spec_id: ${specId}`,
    );
  }
}

// ─── Public endpoints ─────────────────────────────────────────────────

/**
 * GET /api/tfactory/tasks — list every TFactory workspace.
 *
 * Sorted by ``updated_at`` descending (newest first). Empty if the
 * workspace root doesn't exist yet.
 */
export function listTasks(
  options: FetchOptions = {},
): Promise<TFactoryTaskListResponse> {
  return _request<TFactoryTaskListResponse>(TFACTORY_PREFIX, 'json', options);
}

/**
 * GET /api/tfactory/tasks/{spec_id} — full status + artefact meta.
 *
 * Throws TFactoryApiError(400) on malformed spec_id (validated
 * client-side too — no network call when it's malformed),
 * TFactoryApiError(404) if no matching spec.
 */
export async function getTaskDetail(
  specId: string,
  options: FetchOptions = {},
): Promise<TFactoryTaskDetail> {
  _validateSpecId(specId);
  return _request<TFactoryTaskDetail>(
    `${TFACTORY_PREFIX}/${specId}`, 'json', options,
  );
}

/**
 * GET /api/tfactory/tasks/{spec_id}/verdicts.json — Evaluator output.
 *
 * The response is a typed VerdictsDocument. 404 when the spec hasn't
 * reached the Evaluator stage yet (the frontend uses this to grey
 * out the verdict tab).
 */
export async function getVerdicts(
  specId: string,
  options: FetchOptions = {},
): Promise<TFactoryVerdictsDocument> {
  _validateSpecId(specId);
  return _request<TFactoryVerdictsDocument>(
    `${TFACTORY_PREFIX}/${specId}/verdicts.json`, 'json', options,
  );
}

/**
 * GET /api/tfactory/tasks/{spec_id}/triage-report.json — Triager output.
 */
export async function getTriageReportJson(
  specId: string,
  options: FetchOptions = {},
): Promise<Record<string, unknown>> {
  _validateSpecId(specId);
  return _request<Record<string, unknown>>(
    `${TFACTORY_PREFIX}/${specId}/triage-report.json`, 'json', options,
  );
}

/**
 * GET /api/tfactory/tasks/{spec_id}/triage-report.md — Triager MD.
 *
 * Returned as a string so a Markdown viewer component can render it.
 */
export async function getTriageReportMarkdown(
  specId: string,
  options: FetchOptions = {},
): Promise<string> {
  _validateSpecId(specId);
  return _request<string>(
    `${TFACTORY_PREFIX}/${specId}/triage-report.md`, 'text', options,
  );
}

/**
 * GET /api/tfactory/tasks/{spec_id}/ac-fidelity.md — the acceptance-criteria
 * fidelity ledger (verified X/Y, per-AC verified/flagged/unverified + linked
 * screenshots). Returned as a string for the Markdown viewer.
 */
export async function getAcFidelityMarkdown(
  specId: string,
  options: FetchOptions = {},
): Promise<string> {
  _validateSpecId(specId);
  return _request<string>(
    `${TFACTORY_PREFIX}/${specId}/ac-fidelity.md`, 'text', options,
  );
}

/**
 * GET /api/tfactory/tasks/{spec_id}/test-plan.json — Planner output.
 */
export async function getTestPlan(
  specId: string,
  options: FetchOptions = {},
): Promise<Record<string, unknown>> {
  _validateSpecId(specId);
  return _request<Record<string, unknown>>(
    `${TFACTORY_PREFIX}/${specId}/test-plan.json`, 'json', options,
  );
}

/**
 * GET /api/tfactory/tasks/{spec_id}/pr-comment-body.md — fallback PR
 * comment body for when the Triager skipped a real gh pr comment
 * (no PR number in source.json).
 */
export async function getPrCommentBody(
  specId: string,
  options: FetchOptions = {},
): Promise<string> {
  _validateSpecId(specId);
  return _request<string>(
    `${TFACTORY_PREFIX}/${specId}/pr-comment-body.md`, 'text', options,
  );
}

/**
 * Build a portal URL for an evidence artifact.
 *
 * Does NOT make a network request — returns the URL string so the caller
 * can embed it in an ``<img src=...>``, ``<video src=...>``, or anchor tag.
 *
 * The artifact path may include a subdirectory prefix, e.g.
 * ``"screenshots/0001.png"``, ``"video.webm"``, ``"trace.zip"``,
 * ``"network.har"``.
 */
export function evidenceArtifactUrl(
  specId: string,
  testId: string,
  artifact: string,
  projectId?: string,
): string {
  return scoped(`${TFACTORY_PREFIX}/${specId}/evidence/${testId}/${artifact}`, projectId);
}

/**
 * URL for one browser-lane screenshot — use directly as an `<img src>`.
 * Served from findings/screenshots/; authenticated via the same Bearer/cookie
 * path as the other artefact GETs.
 */
export function screenshotUrl(specId: string, file: string, projectId?: string): string {
  return scoped(`${TFACTORY_PREFIX}/${specId}/screenshots/${encodeURIComponent(file)}`, projectId);
}

/** URL for one browser-lane recording — use directly as a `<video src>`. */
export function videoUrl(specId: string, file: string, projectId?: string): string {
  return scoped(`${TFACTORY_PREFIX}/${specId}/videos/${encodeURIComponent(file)}`, projectId);
}

// ─── Visual baselines (#109) ──────────────────────────────────────────

export interface VisualBaselineEntry {
  snapshot: string;
  sizeBytes: number;
}

export interface VisualBaselinesDocument {
  target: string;
  baselines: VisualBaselineEntry[];
}

export interface AcceptBaselineResult {
  accepted: boolean;
  target: string;
  snapshot: string;
  path: string;
}

/** GET …/{spec_id}/visual-baselines?target= — stored baselines for a target. */
export async function listVisualBaselines(
  specId: string,
  target: string,
  options: FetchOptions = {},
): Promise<VisualBaselinesDocument> {
  const ep = `${TFACTORY_PREFIX}/${specId}/visual-baselines?target=${encodeURIComponent(target)}`;
  return _request<VisualBaselinesDocument>(ep, 'json', options);
}

/** URL for one stored baseline image — use directly as an `<img src>`. */
export function visualBaselineImageUrl(
  specId: string,
  target: string,
  snapshot: string,
  projectId?: string,
): string {
  return scoped(`${TFACTORY_PREFIX}/${specId}/visual-baselines/${encodeURIComponent(target)}/${encodeURIComponent(snapshot)}`, projectId);
}

/**
 * POST …/visual-baselines/{target}/{snapshot}/accept — promote a captured
 * screenshot (by workspace-relative path) to the stored baseline.
 */
export async function acceptVisualBaseline(
  specId: string,
  target: string,
  snapshot: string,
  source: string,
  options: FetchOptions = {},
): Promise<AcceptBaselineResult> {
  const ep = `${TFACTORY_PREFIX}/${specId}/visual-baselines/${encodeURIComponent(target)}/${encodeURIComponent(snapshot)}/accept`;
  return _post<AcceptBaselineResult>(ep, { source }, options);
}

// ─── Regression suite (RFC-0018 #489) ─────────────────────────────────

export interface RegressionTotals {
  total: number;
  passed: number;
  failed: number;
  skipped: number;
  quarantined: number;
}

export interface RegressionRunSummary {
  run_id: string;
  ran_at: string;
  commit: string | null;
  totals: RegressionTotals;
  coverage_pct: number | null;
}

export interface RegressionDiffDto {
  run_id: string;
  baseline_run_id: string | null;
  has_regressions: boolean;
  counts: Record<string, number>;
  entries: Record<string, string>;
}

export interface CoveragePointDto {
  run_id: string;
  ran_at: string;
  coverage_pct: number;
  commit: string | null;
}

export interface RegressionQuarantineEntry {
  test_id: string;
  reason: string;
  since_run: string;
  flip_rate: number | null;
}

export interface RegressionSummary {
  latest_run_id: string | null;
  baseline_run_id: string | null;
  has_regressions: boolean | null;
  runs: RegressionRunSummary[];
  latest: Record<string, unknown> | null;
  latest_diff: RegressionDiffDto | null;
  latest_drift: Record<string, unknown> | null;
  coverage_trend: CoveragePointDto[];
  quarantined: RegressionQuarantineEntry[];
}

/** GET /api/projects/{projectId}/regression — the portal regression read-model. */
export async function getRegressionSummary(
  projectId: string,
  options: FetchOptions = {},
): Promise<RegressionSummary> {
  const ep = `${API_BASE}/projects/${encodeURIComponent(projectId)}/regression`;
  return _request<RegressionSummary>(ep, 'json', options);
}

// ─── Internal exports for tests ───────────────────────────────────────

export const _internalForTests = {
  TFACTORY_PREFIX,
  _validateSpecId,
  evidenceArtifactUrl,
};
