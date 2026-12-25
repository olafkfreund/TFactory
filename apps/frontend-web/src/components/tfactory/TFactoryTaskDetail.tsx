/**
 * Per-task detail view — the operator's review surface.
 *
 * Tab-bar over the artefact surfaces that matter for the merge/dismiss
 * decision:
 *   - Status     (a labelled lifecycle panel — NOT a raw JSON dump)
 *   - Lanes      (the LaneStatusGrid, lit by lane_progress)
 *   - Verdicts   (per-test cards, bucketed accept/flag/reject, 5 signals)
 *   - Report     (the rendered triage_report.md, via MarkdownBody)
 *   - Logs / Evidence
 *
 * Tabs whose artefact is absent are disabled. All colour comes from the
 * Gruvbox theme tokens (bg-card, text-foreground, success/warning/destructive/
 * info) so it renders correctly in both light and dark mode.
 */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { AlertTriangle, Loader2 } from 'lucide-react';

import { formatRelativeTime } from '../../lib/utils';
import { MarkdownBody } from '../ui/MarkdownBody';
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
  AlertDialogTrigger,
} from '../ui/alert-dialog';
import {
  TFactoryApiError,
  deleteSpec,
  dismissRun,
  evidenceArtifactUrl,
  getAcFidelityMarkdown,
  getTaskDetail,
  getTriageReportMarkdown,
  screenshotUrl,
  videoUrl,
  getVerdicts,
  mergeAcceptedTests,
  type EvidenceUrls,
  type MergeResult,
  type TFactoryTaskDetail as TaskDetail,
  type TFactoryVerdict,
} from '../../lib/tfactory-api';
import { LaneStatusGrid } from './LaneStatusGrid';
import { TFactoryLogViewer } from './TFactoryLogViewer';
import { VisualBaselines } from './VisualBaselines';
import { RegressionPanel } from './RegressionPanel';
import { usePageVisibility, useVisibilityAwarePolling } from '../../hooks/useVisibilityAwarePolling';

type Tab =
  | 'status'
  | 'lanes'
  | 'verdicts'
  | 'report'
  | 'acceptance'
  | 'logs'
  | 'evidence'
  | 'regression';

interface Props {
  specId: string;
  projectId?: string;
  fetchFn?: typeof fetch;
  wsFactory?: (url: string) => WebSocket;
  /**
   * Background auto-refresh interval in ms so live status/lane changes
   * (e.g. a watchdog `stalled` flip, #95) appear without a manual reload.
   * Set to 0 to disable. Default 5000.
   */
  pollMs?: number;
  /** Called after the spec was deleted; without it no Delete button is shown. */
  onDeleted?: () => void;
}

// ── Status severity → theme token ───────────────────────────────────

type Severity = 'success' | 'warning' | 'destructive' | 'info' | 'muted';

export function statusSeverity(status: string | null, outcome?: string | null): Severity {
  if (!status) return 'muted';
  // all-reject and other failed triages: the envelope says failure (#1706)
  if (status === 'triaged' && outcome === 'failure') return 'destructive';
  const s = status.toLowerCase();
  if (s.includes('failed') || s.includes('stuck') || s.includes('stalled') || s.includes('error'))
    return 'destructive';
  if (s.endsWith('_empty')) return 'muted';
  if (s.includes('triaged') || s.includes('generated') || s.includes('accept')) return 'success';
  if (s.includes('replan') || s.includes('flag') || s.includes('warn')) return 'warning';
  if (
    s.includes('planning') || s.includes('generating') || s.includes('evaluating') ||
    s.includes('running') || s.includes('pending') || s.includes('in_flight') || s.includes('started')
  ) return 'info';
  return 'muted';
}

const SEV_PILL: Record<Severity, string> = {
  success: 'bg-success/15 text-success border-success/30',
  warning: 'bg-warning/15 text-warning border-warning/30',
  destructive: 'bg-destructive/15 text-destructive border-destructive/30',
  info: 'bg-info/15 text-info border-info/30',
  muted: 'bg-muted text-muted-foreground border-border',
};

function StatusPill({ value, outcome }: { value: string | null; outcome?: string | null }) {
  const sev = statusSeverity(value, outcome);
  return (
    <span className={`inline-flex items-center rounded-md border px-2 py-0.5 font-mono text-xs ${SEV_PILL[sev]}`}>
      {value ?? 'unknown'}
    </span>
  );
}

// ── Status panel (replaces the raw <pre>) ───────────────────────────

function StatusPanel({ statusJson, outcome }: { statusJson: Record<string, unknown>; outcome?: string | null }) {
  const status = (statusJson.status as string | undefined) ?? null;
  const phase = (statusJson.phase as string | undefined) ?? null;
  const lane = (statusJson.lane_progress as Record<string, string | null> | undefined) ?? {};
  const subtaskCount = statusJson.subtask_count as number | undefined;
  const testsGenerated = statusJson.tests_generated as number | undefined;
  const created = statusJson.created_at as string | undefined;
  const updated = statusJson.updated_at as string | undefined;
  const warnings = (statusJson.planner_warnings as string[] | undefined) ?? [];
  const evaluatorError = statusJson.evaluator_error as string | undefined;
  const handback = statusJson.handback_delivery as { state?: string; reason?: string } | null | undefined;

  return (
    <div data-testid="status-panel" className="space-y-4">
      {/* Lifecycle strip */}
      <div className="flex flex-wrap items-center gap-2 rounded-lg border border-border bg-card p-3">
        <span className="text-xs uppercase tracking-wide text-muted-foreground">Status</span>
        <StatusPill value={status} outcome={outcome} />
        {phase && (
          <>
            <span className="text-muted-foreground">·</span>
            <span className="font-mono text-xs text-muted-foreground">{phase}</span>
          </>
        )}
      </div>

      {/* Hard error callout */}
      {evaluatorError && (
        <div role="alert" className="flex items-start gap-2 rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-sm text-destructive">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
          <div>
            <p className="font-medium">Evaluator error</p>
            <p className="font-mono text-xs opacity-90">{evaluatorError}</p>
          </div>
        </div>
      )}

      {/* Correction AIFactory has not taken (#1903) */}
      {(handback?.state === 'retrying' || handback?.state === 'failed') && (
        <div role="alert" className="flex items-start gap-2 rounded-lg border border-warning/30 bg-warning/10 p-3 text-sm text-warning">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
          <div>
            <p className="font-medium">
              {handback.state === 'failed'
                ? 'Correction not delivered to AIFactory'
                : 'Correction waiting for AIFactory, will be sent again'}
            </p>
            <p className="font-mono text-xs opacity-90">{handback.reason}</p>
          </div>
        </div>
      )}

      {/* Lane progress chips */}
      {Object.keys(lane).length > 0 && (
        <div>
          <p className="mb-1.5 text-xs uppercase tracking-wide text-muted-foreground">Lanes</p>
          <div className="flex flex-wrap gap-1.5">
            {Object.entries(lane).map(([name, st]) => (
              <span
                key={name}
                className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 text-xs ${SEV_PILL[statusSeverity(st)]}`}
              >
                <span className="font-medium capitalize">{name}</span>
                <span className="font-mono opacity-80">{st ?? '—'}</span>
              </span>
            ))}
          </div>
        </div>
      )}

      {/* Counts */}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <Stat label="Subtasks" value={subtaskCount} />
        <Stat label="Tests generated" value={testsGenerated} />
        <Stat label="Created" value={fmt(created)} mono />
        <Stat label="Updated" value={fmt(updated)} mono />
      </div>

      {warnings.length > 0 && (
        <div className="rounded-lg border border-warning/30 bg-warning/10 p-3 text-sm text-warning">
          <p className="font-medium">Planner warnings</p>
          <ul className="ml-4 list-disc">
            {warnings.map((w, i) => <li key={i}>{w}</li>)}
          </ul>
        </div>
      )}
    </div>
  );
}

function Stat({ label, value, mono }: { label: string; value: unknown; mono?: boolean }) {
  return (
    <div className="rounded-lg border border-border bg-card p-2.5">
      <p className="text-[10px] uppercase tracking-wide text-muted-foreground">{label}</p>
      <p className={`text-sm text-foreground ${mono ? 'font-mono text-xs' : 'font-semibold'}`}>
        {value === undefined || value === null || value === '' ? '—' : String(value)}
      </p>
    </div>
  );
}

function fmt(iso?: string): string {
  if (!iso) return '';
  // Humanised relative time ("2d ago"), consistent with the home + cloud lists.
  return formatRelativeTime(iso) || iso;
}

// ── Tab button ──────────────────────────────────────────────────────

interface TabButtonProps {
  tab: Tab;
  active: Tab;
  disabled?: boolean;
  onClick: (tab: Tab) => void;
  label: string;
  badge?: number;
}

function TabButton({ tab, active, disabled, onClick, label, badge }: TabButtonProps) {
  const isActive = active === tab;
  return (
    <button
      type="button"
      role="tab"
      aria-selected={isActive}
      aria-controls={`tab-panel-${tab}`}
      disabled={disabled}
      onClick={() => onClick(tab)}
      data-testid={`tab-${tab}`}
      data-active={isActive ? 'true' : 'false'}
      className={[
        'inline-flex items-center gap-1.5 px-3 py-2 text-sm font-medium border-b-2 transition-colors',
        isActive
          ? 'border-primary text-foreground'
          : 'border-transparent text-muted-foreground hover:text-foreground',
        disabled ? 'opacity-40 cursor-not-allowed' : 'cursor-pointer',
      ].join(' ')}
    >
      {label}
      {typeof badge === 'number' && badge > 0 && (
        <span className="rounded-full bg-muted px-1.5 text-[10px] text-muted-foreground">{badge}</span>
      )}
    </button>
  );
}

// ── Verdict signal encodings ────────────────────────────────────────

const VERDICT_STYLE: Record<string, string> = {
  accept: 'bg-success/15 text-success border-success/30',
  reject: 'bg-destructive/15 text-destructive border-destructive/30',
  flag: 'bg-warning/15 text-warning border-warning/30',
};

function VerdictBadge({ verdict }: { verdict: string }) {
  return (
    <span
      data-testid={`verdict-badge-${verdict}`}
      className={`inline-block rounded-full border px-2 py-0.5 text-xs font-medium ${VERDICT_STYLE[verdict] ?? SEV_PILL.muted}`}
    >
      {verdict}
    </span>
  );
}

function MutationChip({ value }: { value?: string }) {
  if (!value) return <Dash />;
  const killed = value.toLowerCase().includes('kill');
  const survived = value.toLowerCase().includes('surviv');
  const cls = killed ? SEV_PILL.success : survived ? SEV_PILL.destructive : SEV_PILL.muted;
  const label = killed ? 'KILLED' : survived ? 'SURVIVED' : value;
  return <span className={`inline-block rounded border px-1.5 py-0.5 font-mono text-[10px] ${cls}`}>{label}</span>;
}

function StabilityChip({ value }: { value?: string }) {
  if (!value) return <Dash />;
  const v = value.toLowerCase();
  const cls = v.includes('consistent_pass') || v === 'stable'
    ? SEV_PILL.success
    : v.includes('fail') ? SEV_PILL.destructive : SEV_PILL.warning;
  return <span className={`inline-block rounded border px-1.5 py-0.5 font-mono text-[10px] ${cls}`}>{value}</span>;
}

function SemanticPill({ value }: { value?: 'high' | 'medium' | 'low' }) {
  if (!value) return <Dash />;
  const cls = value === 'high' ? SEV_PILL.success : value === 'low' ? SEV_PILL.destructive : SEV_PILL.warning;
  return <span className={`inline-block rounded-full border px-1.5 py-0.5 text-[10px] ${cls}`}>{value}</span>;
}

function LintFlag({ value }: { value?: string }) {
  if (!value || value === 'no_findings') return <span className="text-muted-foreground text-xs">clean</span>;
  return <span className={`inline-block rounded border px-1.5 py-0.5 font-mono text-[10px] ${SEV_PILL.warning}`}>{value}</span>;
}

function CoverageBar({ pct }: { pct?: number }) {
  if (pct === undefined || pct === null) return <Dash />;
  const clamped = Math.max(0, Math.min(100, pct));
  return (
    <div className="flex items-center gap-1.5">
      <div className="h-1.5 w-16 overflow-hidden rounded-full bg-muted">
        <div className="h-full rounded-full bg-success" style={{ width: `${clamped}%` }} />
      </div>
      <span className="font-mono text-[10px] text-muted-foreground">{pct}%</span>
    </div>
  );
}

function Dash() {
  return <span className="text-muted-foreground">—</span>;
}

function VerdictCard({ v }: { v: TFactoryVerdict }) {
  const s = v.signals_summary ?? {};
  return (
    <div
      data-testid={`verdict-row-${v.test_id}`}
      className="rounded-lg border border-border bg-card p-3 space-y-2"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono text-xs text-foreground break-all">{v.test_id}</span>
        <VerdictBadge verdict={v.verdict} />
      </div>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-xs">
        <Signal label="cov"><CoverageBar pct={s.coverage_delta_pct} /></Signal>
        <Signal label="stability"><StabilityChip value={s.stability} /></Signal>
        <Signal label="mutation"><MutationChip value={s.mutation} /></Signal>
        <Signal label="lint"><LintFlag value={s.lint_promotion} /></Signal>
        <Signal label="semantic"><SemanticPill value={v.semantic_relevance} /></Signal>
      </div>
      {v.reasons?.length > 0 && (
        <ul className="ml-4 list-disc text-xs text-muted-foreground">
          {v.reasons.slice(0, 3).map((r, i) => <li key={i}>{r}</li>)}
        </ul>
      )}
    </div>
  );
}

function Signal({ label, children }: { label: string; children: ReactNode }) {
  return (
    <span className="inline-flex items-center gap-1">
      <span className="text-[10px] uppercase tracking-wide text-muted-foreground">{label}</span>
      {children}
    </span>
  );
}

// ── Merge / dismiss action bar (the human review gate) ──────────────

function MergeActionBar({ specId, projectId, verdicts, fetchFn }: {
  specId: string;
  projectId?: string;
  verdicts: TFactoryVerdict[];
  fetchFn?: typeof fetch;
}) {
  const acceptCount = verdicts.filter((v) => v.verdict === 'accept').length;
  const flagCount = verdicts.filter((v) => v.verdict === 'flag').length;
  const [dryRun, setDryRun] = useState(true);
  const [branch, setBranch] = useState('');
  const [includeFlagged, setIncludeFlagged] = useState(false);
  const [busy, setBusy] = useState<'merge' | 'dismiss' | null>(null);
  const [result, setResult] = useState<MergeResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState(false);

  const onMerge = async () => {
    setBusy('merge'); setError(null); setResult(null);
    try {
      const r = await mergeAcceptedTests(specId, {
        dry_run: dryRun,
        target_branch: branch.trim() || undefined,
        include_flagged: includeFlagged,
      }, { fetchFn, projectId });
      setResult(r);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally { setBusy(null); }
  };
  const onDismiss = async () => {
    setBusy('dismiss'); setError(null);
    try { await dismissRun(specId, { fetchFn, projectId }); setDismissed(true); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(null); }
  };

  return (
    <div data-testid="merge-action-bar" className="rounded-lg border border-border bg-card p-3 space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          data-testid="merge-btn"
          disabled={acceptCount === 0 || busy !== null || dismissed}
          onClick={onMerge}
          className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground disabled:opacity-40 hover:bg-primary/90"
        >
          {busy === 'merge' && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />}
          {dryRun ? 'Preview merge' : 'Merge'} {acceptCount} accepted{includeFlagged && flagCount ? ` + ${flagCount} flagged` : ''}
        </button>
        <button
          type="button"
          data-testid="dismiss-btn"
          disabled={busy !== null || dismissed}
          onClick={onDismiss}
          className="rounded-md border border-border px-3 py-1.5 text-sm text-muted-foreground hover:text-foreground disabled:opacity-40"
        >
          Dismiss run
        </button>
        <label className="ml-auto flex items-center gap-1.5 text-xs text-muted-foreground">
          <input type="checkbox" checked={dryRun} onChange={(e) => setDryRun(e.target.checked)} data-testid="dry-run-toggle" />
          Dry run
        </label>
        {flagCount > 0 && (
          <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
            <input type="checkbox" checked={includeFlagged} onChange={(e) => setIncludeFlagged(e.target.checked)} />
            include flagged
          </label>
        )}
      </div>
      <input
        type="text"
        value={branch}
        onChange={(e) => setBranch(e.target.value)}
        placeholder="target branch (defaults to the handover branch)"
        className="w-full rounded-md border border-border bg-background px-2 py-1 font-mono text-xs text-foreground"
        data-testid="target-branch"
      />
      {!dryRun && (
        <p className="text-xs text-muted-foreground">
          Merge commits the tests to the task's branch and pushes it to origin, when the task has one. That branch can be the default branch.
        </p>
      )}
      {acceptCount === 0 && (
        <p className="text-xs text-muted-foreground">No accepted tests — nothing to merge. Dismiss the run or re-evaluate.</p>
      )}
      {dismissed && <p className="text-sm text-warning">Run dismissed.</p>}
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {result && (
        <div className="space-y-1.5 rounded-md border border-border bg-muted/40 p-2 text-xs">
          <p className={result.ok ? 'text-success' : 'text-destructive'}>
            {result.dry_run ? 'Dry run' : 'Committed'} · {result.ok ? 'ok' : `failed: ${result.error}`}
            {!result.dry_run && result.ok && (result.unchanged
              ? ' · already on the branch, nothing new'
              : !result.pushed && ' · local commit only, not pushed')}
            {result.commit_sha && <> · <span className="font-mono">{result.commit_sha.slice(0, 10)}</span></>}
          </p>
          <p className="text-muted-foreground">{result.files.length} file(s) → <span className="font-mono">{result.branch}</span></p>
          <ul className="ml-4 list-disc font-mono text-muted-foreground">
            {result.files.slice(0, 8).map((f) => <li key={f}>{f}</li>)}
          </ul>
          {result.dry_run && result.argv.length > 0 && (
            <details>
              <summary className="cursor-pointer text-muted-foreground">git commands (preview)</summary>
              <pre className="mt-1 overflow-auto whitespace-pre-wrap font-mono text-[10px] text-muted-foreground">
                {result.argv.map((a) => a.join(' ')).join('\n')}
              </pre>
            </details>
          )}
        </div>
      )}
    </div>
  );
}

function VerdictBuckets({ verdicts }: { verdicts: TFactoryVerdict[] }) {
  if (verdicts.length === 0) {
    return <p className="p-4 text-sm text-muted-foreground">No verdicts yet.</p>;
  }
  // Lead with flag (the human-attention queue), then accept, then reject.
  const order: Array<TFactoryVerdict['verdict']> = ['flag', 'accept', 'reject'];
  const groups = order
    .map((k) => ({ k, items: verdicts.filter((v) => v.verdict === k) }))
    .filter((g) => g.items.length > 0);
  return (
    <div data-testid="verdict-table" className="space-y-4">
      <div className="flex flex-wrap gap-2">
        {order.map((k) => {
          const n = verdicts.filter((v) => v.verdict === k).length;
          return (
            <span key={k} className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs ${VERDICT_STYLE[k]}`}>
              <span className="font-semibold">{n}</span>
              <span className="capitalize">{k}</span>
            </span>
          );
        })}
      </div>
      {groups.map((g) => (
        <section key={g.k}>
          <h4 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground capitalize">
            {g.k} · {g.items.length}
          </h4>
          <div className="space-y-2">
            {g.items.map((v) => <VerdictCard key={v.test_id} v={v} />)}
          </div>
        </section>
      ))}
    </div>
  );
}

// ── Evidence panel ──────────────────────────────────────────────────

function scopedArtifactUrl(url: string, projectId?: string): string {
  if (!projectId || !/^\/api\/tfactory\/tasks\/[^/]+\/(?:evidence|screenshots|videos)\//.test(url)) return url;
  const parsed = new URL(url, window.location.origin);
  parsed.searchParams.set('project_id', projectId);
  return parsed.pathname + parsed.search + parsed.hash;
}

function EvidenceTestRow({ specId, projectId, testId, urls }: { specId: string; projectId?: string; testId: string; urls: EvidenceUrls }) {
  const screenshots: string[] = Array.isArray(urls.screenshots)
    ? urls.screenshots : typeof urls.screenshots === 'string' ? [urls.screenshots] : [];
  const videoUrl = typeof urls.video === 'string' ? urls.video : null;
  const traceUrl = typeof urls.trace === 'string' ? urls.trace : null;
  const networkUrl = typeof urls.network === 'string' ? urls.network : null;
  const buildUrl = (p: string) => p.startsWith('/api/')
    ? scopedArtifactUrl(p, projectId)
    : evidenceArtifactUrl(specId, testId, p, projectId);

  return (
    <div data-testid={`evidence-row-${testId}`} className="rounded-lg border border-border bg-card p-3 space-y-2">
      <h4 className="font-mono text-xs font-semibold text-foreground">{testId}</h4>
      {screenshots.length > 0 && (
        <div data-testid="evidence-screenshots" className="flex flex-wrap gap-2">
          {screenshots.map((url) => {
            const full = buildUrl(url);
            const name = url.split('/').pop() ?? 'screenshot';
            return (
              <a key={full} href={full} target="_blank" rel="noopener noreferrer">
                <img src={full} alt={`Screenshot ${name}`} title={name}
                  className="h-24 w-auto rounded border border-border object-cover"
                  data-testid={`evidence-screenshot-img-${name}`} />
              </a>
            );
          })}
        </div>
      )}
      {videoUrl && (
        <div data-testid="evidence-video">
          {/* eslint-disable-next-line jsx-a11y/media-has-caption */}
          <video src={buildUrl(videoUrl)} controls className="max-h-48 w-full rounded" data-testid="evidence-video-player" />
        </div>
      )}
      <div className="flex flex-wrap gap-2">
        {traceUrl && (
          <a href={buildUrl(traceUrl)} download data-testid="evidence-trace-download"
            className="rounded bg-muted px-2 py-1 text-xs text-foreground hover:bg-muted/70">Download trace.zip</a>
        )}
        {networkUrl && (
          <a href={buildUrl(networkUrl)} download data-testid="evidence-har-download"
            className="rounded bg-muted px-2 py-1 text-xs text-foreground hover:bg-muted/70">Download network.har</a>
        )}
      </div>
    </div>
  );
}

function EvidenceTab({
  specId,
  projectId,
  evidenceByTest,
  screenshots,
  videos,
  loading,
}: {
  /** verdicts.json is on its way, so per-test rows may still appear. */
  loading: boolean;
  specId: string;
  projectId?: string;
  evidenceByTest: Record<string, EvidenceUrls>;
  screenshots: string[];
  videos: string[];
}) {
  const entries = Object.entries(evidenceByTest);
  const hasPerTest = entries.length > 0;
  const hasBrowserMedia = screenshots.length > 0 || videos.length > 0;
  return (
    <div data-testid="evidence-panel" className="space-y-3 p-1">
      {loading && (
        <div role="status" className="p-4 text-sm text-muted-foreground">Loading evidence…</div>
      )}
      {/* Browser-lane screenshots + recordings (the Nix Job's findings/), the
          same gallery the Acceptance tab shows — so the Evidence tab is the
          dedicated home for captured artifacts and isn't empty when they exist. */}
      <EvidenceGallery specId={specId} projectId={projectId} screenshots={screenshots} videos={videos} />
      {/* Visual-regression baselines for a target (#109) — view + accept. */}
      <VisualBaselines specId={specId} projectId={projectId} />
      {hasPerTest ? (
        entries.map(([testId, urls]) => (
          <EvidenceTestRow key={testId} specId={specId} projectId={projectId} testId={testId} urls={urls} />
        ))
      ) : (
        !hasBrowserMedia && !loading && (
          <p data-testid="evidence-empty" className="p-4 text-sm text-muted-foreground">
            No per-test evidence captured yet — evidence is collected after tests run.
          </p>
        )
      )}
    </div>
  );
}

// ── Browser-lane evidence gallery (screenshots + recordings) ──────────
//
// Renders the actual PNGs and Playwright recordings the browser lane captured
// (served from findings/screenshots/ + findings/videos/). <img>/<video> src
// carry the session cookie like the visual-baseline images, so they render for
// a logged-in operator. This is the *visible* proof behind the AC-fidelity
// ledger's "Verified X/Y" headline.

function EvidenceGallery({
  specId,
  projectId,
  screenshots,
  videos,
}: {
  specId: string;
  projectId?: string;
  screenshots: string[];
  videos: string[];
}) {
  if (screenshots.length === 0 && videos.length === 0) {
    return (
      <p data-testid="evidence-gallery-empty" className="mt-4 p-4 text-sm text-muted-foreground">
        No screenshots or recordings captured — the browser lane produces these when it runs.
      </p>
    );
  }
  return (
    <div data-testid="evidence-gallery" className="mt-4 space-y-4">
      {videos.length > 0 && (
        <section>
          <h3 className="mb-2 text-sm font-semibold text-foreground">
            Recordings ({videos.length})
          </h3>
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            {videos.map((file) => (
              <figure key={file} className="rounded-lg border border-border bg-card p-2">
                {/* Evidence screencasts are silent screen recordings with no
                    caption track; `muted` satisfies jsx-a11y/media-has-caption. */}
                <video
                  data-testid={`evidence-video-${file}`}
                  src={videoUrl(specId, file, projectId)}
                  controls
                  muted
                  className="w-full rounded"
                />
                <figcaption className="mt-1 truncate text-xs text-muted-foreground" title={file}>
                  {file}
                </figcaption>
              </figure>
            ))}
          </div>
        </section>
      )}
      {screenshots.length > 0 && (
        <section>
          <h3 className="mb-2 text-sm font-semibold text-foreground">
            Screenshots ({screenshots.length})
          </h3>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {screenshots.map((file) => (
              <figure key={file} className="rounded-lg border border-border bg-card p-2">
                <a href={screenshotUrl(specId, file, projectId)} target="_blank" rel="noreferrer">
                  <img
                    data-testid={`evidence-shot-${file}`}
                    src={screenshotUrl(specId, file, projectId)}
                    alt={file}
                    loading="lazy"
                    className="w-full rounded border border-border"
                  />
                </a>
                <figcaption className="mt-1 truncate text-xs text-muted-foreground" title={file}>
                  {file}
                </figcaption>
              </figure>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}

// ── Following the run ────────────────────────────────────────────────

// The server's final statuses (workspace_status, liveness_sweep).
// ``evaluator_failed`` is left out: the Triager can still run after it.
const ENDED_STATUSES = new Set([
  'triaged', 'triaged_empty', 'triager_failed', 'failed', 'planner_failed',
  'gen_functional_failed', 'generated_empty', 'stuck', 'reviewed', 'review_failed',
  'source_checkout_failed',
]);

function runEnded(statusJson: Record<string, unknown>): boolean {
  const handback = statusJson.handback_delivery as { state?: string } | null | undefined;
  return ENDED_STATUSES.has(String(statusJson.status))
    && !statusJson.verify_pending && handback?.state !== 'retrying';
}

/**
 * One run artefact: fetched when wanted, and again once the run changed
 * (``runKey``). ``keepCurrent`` also refetches a loaded one while unwanted, for
 * badges and counts. An answer to a superseded request is dropped. A failure
 * keeps the old data (not on 404) and is retried on the next tab click
 * (``visit``).
 */
function useRunDoc<T>(
  wanted: boolean, runKey: string, load: () => Promise<T>, missing: string,
  visit: number, keepCurrent = false,
) {
  const [doc, setDoc] = useState<{ data: T | null; error: string | null; loading: boolean }>(
    { data: null, error: null, loading: false },
  );
  const latest = useRef<{ runKey: string; load: () => Promise<T> } | null>(null);

  const follow = keepCurrent && doc.data !== null;

  useEffect(() => {
    // The run moved on: an answer still on its way is for the old state.
    if (latest.current && latest.current.runKey !== runKey) latest.current = null;
    if (!wanted && !follow) return;
    if (latest.current?.runKey === runKey && latest.current.load === load) return;
    const request = { runKey, load };
    latest.current = request;
    setDoc((d) => ({ ...d, error: null, loading: true }));
    load().then(
      (data) => {
        if (latest.current === request) setDoc({ data, error: null, loading: false });
      },
      (err: unknown) => {
        if (latest.current !== request) return;
        latest.current = null;
        const gone = err instanceof TFactoryApiError && err.status === 404;
        const error = gone ? missing : err instanceof Error ? err.message : String(err);
        setDoc((d) => ({ data: gone ? null : d.data, error, loading: false }));
      },
    );
  }, [wanted, follow, runKey, load, missing, visit]);

  return doc;
}

// ── Delete ───────────────────────────────────────────────────────────

function DeleteSpecButton({ projectId, specId, fetchFn, onDeleted }: {
  projectId: string; specId: string; fetchFn?: typeof fetch; onDeleted: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const onDelete = async () => {
    setBusy(true); setError(null);
    try { await deleteSpec(projectId, specId, { fetchFn }); onDeleted(); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); setBusy(false); }
  };
  return (
    <>
      <AlertDialog>
        <AlertDialogTrigger data-testid="delete-spec-btn" disabled={busy} className="text-xs text-destructive hover:underline disabled:opacity-50">
          Delete
        </AlertDialogTrigger>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete {specId}?</AlertDialogTitle>
            <AlertDialogDescription>
              Its workspace, tests, verdicts and evidence are removed. This cannot be undone.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction data-testid="delete-spec-confirm" onClick={onDelete}>Delete</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {error && <span role="alert" className="text-xs text-destructive">{error}</span>}
    </>
  );
}

// ── Main component ───────────────────────────────────────────────────

export function TFactoryTaskDetail({ specId, projectId, fetchFn, wsFactory, pollMs = 5000, onDeleted }: Props) {
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(true);
  const [activeTab, setActiveTab] = useState<Tab>('status');
  const [retries, setRetries] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoadingDetail(true);
    setDetailError(null);
    getTaskDetail(specId, { fetchFn, projectId })
      .then((d) => { if (!cancelled) { setDetail(d); setLoadingDetail(false); } })
      .catch((err: unknown) => {
        if (cancelled) return;
        setDetailError(err instanceof Error ? err.message : String(err));
        setLoadingDetail(false);
      });
    return () => { cancelled = true; };
  }, [specId, projectId, fetchFn, retries]);

  // Background auto-refresh: re-fetch the detail on an interval so live
  // status/lane changes (e.g. a watchdog `stalled` flip, #95) surface without
  // a manual reload. Visibility-aware — pauses while the tab is hidden and
  // refetches the moment it returns to the foreground. Updates only on success:
  // a transient poll error keeps the last-good detail rather than erroring.
  // Polls and clicks can overlap: an answer older than the one shown is dropped.
  const sent = useRef(0);
  const applied = useRef(0);
  const refreshDetail = () => {
    const n = ++sent.current;
    getTaskDetail(specId, { fetchFn, projectId })
      .then((d) => {
        if (n <= applied.current) return;
        applied.current = n;
        setDetail(d);
      })
      .catch(() => {
        /* keep last-good detail on a transient poll error */
      });
  };
  // A finished run has no timer. A tab click, or coming back to the page, looks
  // again (a rerun or hand-back).
  const ended = detail ? runEnded(detail.status_json) : false;
  // Nothing to poll before the first load worked; a failed one has Retry.
  useVisibilityAwarePolling(refreshDetail, !detail || ended ? 0 : pollMs);

  const visible = usePageVisibility();
  useEffect(() => {
    if (visible && ended) refreshDetail();
    // Only a change of visibility may run this, not a change of `ended`.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visible]);

  const [visit, setVisit] = useState(0);
  const onSelectTab = (tab: Tab) => {
    setActiveTab(tab);
    setVisit((n) => n + 1);
    if (ended) refreshDetail();
  };

  // The artefacts follow the detail: a new status or status time means refetch.
  const runKey = `${String(detail?.status_json.status)}|${String(detail?.status_json.updated_at)}`;
  const loadVerdicts = useCallback(
    () => getVerdicts(specId, { fetchFn, projectId }), [specId, projectId, fetchFn]);
  const loadReport = useCallback(
    () => getTriageReportMarkdown(specId, { fetchFn, projectId }), [specId, projectId, fetchFn]);
  const loadAc = useCallback(
    () => getAcFidelityMarkdown(specId, { fetchFn, projectId }), [specId, projectId, fetchFn]);

  // Evidence rows come from verdicts.json too.
  const verdictsAvailable = detail?.artefacts.verdicts?.exists ?? false;
  const verdictsDoc = useRunDoc(
    verdictsAvailable && (activeTab === 'verdicts' || activeTab === 'evidence'),
    runKey, loadVerdicts, 'No verdicts yet — task hasn\'t reached the Evaluator.', visit, true);
  const reportDoc = useRunDoc(
    activeTab === 'report', runKey, loadReport, 'No report yet — task hasn\'t reached the Triager.',
    visit);
  const acDoc = useRunDoc(
    activeTab === 'acceptance', runKey, loadAc,
    'No acceptance ledger yet — task hasn\'t reached the Triager.', visit);
  const verdicts = verdictsDoc.data;

  const evidenceByTest = useMemo(() => {
    const byTest: Record<string, EvidenceUrls> = {};
    for (const v of verdicts?.verdicts ?? []) {
      if (v.evidence_urls && Object.keys(v.evidence_urls).length > 0) byTest[v.test_id] = v.evidence_urls;
    }
    return byTest;
  }, [verdicts]);

  if (loadingDetail) {
    return (
      <div role="status" className="flex items-center gap-2 p-6 text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
        <span>Loading task…</span>
      </div>
    );
  }
  if (detailError) {
    return (
      <div role="alert" className="flex items-center gap-2 p-6 text-destructive">
        <AlertTriangle className="h-4 w-4" aria-hidden />
        <span>{detailError}</span>
        <button type="button" className="underline" onClick={() => setRetries((n) => n + 1)}>
          Retry
        </button>
      </div>
    );
  }
  if (!detail) {
    return <div role="alert" className="p-6 text-destructive">No detail returned.</div>;
  }

  const status = (detail.status_json.status as string | undefined) ?? null;
  const reportAvailable = detail.artefacts.triage_report_md?.exists ?? false;
  const acAvailable = detail.artefacts.ac_fidelity_md?.exists ?? false;
  const evidenceAvailable =
    verdictsAvailable ||
    (detail.artefacts.screenshots?.exists ?? false) ||
    (detail.artefacts.videos?.exists ?? false);

  const laneProgress = detail.status_json.lane_progress as Record<string, string | null> | undefined;
  const laneStatuses = laneProgress ?? { unit: status };
  const verdictCount = verdicts?.verdicts.length;

  return (
    <div data-testid="tfactory-task-detail" className="flex flex-col gap-4">
      <header className="flex items-baseline gap-2 border-b border-border pb-3">
        <h2 className="text-lg font-semibold text-foreground">{detail.spec_id}</h2>
        <span className="text-xs text-muted-foreground">project {detail.project_id}</span>
        <span className="ml-auto"><StatusPill value={status} outcome={detail.outcome} /></span>
        {onDeleted && <DeleteSpecButton projectId={detail.project_id} specId={specId} fetchFn={fetchFn} onDeleted={onDeleted} />}
      </header>

      <div role="tablist" className="flex flex-wrap border-b border-border">
        <TabButton tab="status" active={activeTab} onClick={onSelectTab} label="Status" />
        <TabButton tab="lanes" active={activeTab} onClick={onSelectTab} label="Lanes" />
        <TabButton tab="verdicts" active={activeTab} onClick={onSelectTab} label="Verdicts" disabled={!verdictsAvailable} badge={verdictCount} />
        <TabButton tab="report" active={activeTab} onClick={onSelectTab} label="Report" disabled={!reportAvailable} />
        <TabButton tab="acceptance" active={activeTab} onClick={onSelectTab} label="Acceptance" disabled={!acAvailable} />
        <TabButton tab="logs" active={activeTab} onClick={onSelectTab} label="Logs" />
        <TabButton tab="evidence" active={activeTab} onClick={onSelectTab} label="Evidence" disabled={!evidenceAvailable} />
        <TabButton tab="regression" active={activeTab} onClick={onSelectTab} label="Regression" />
      </div>

      <div role="tabpanel" id={`tab-panel-${activeTab}`} data-testid={`panel-${activeTab}`}>
        {activeTab === 'status' && (
          <StatusPanel statusJson={detail.status_json as Record<string, unknown>} outcome={detail.outcome} />
        )}
        {activeTab === 'lanes' && (
          <LaneStatusGrid laneStatuses={laneStatuses} outcome={laneProgress ? undefined : detail.outcome} />
        )}
        {activeTab === 'verdicts' && (
          <>
            {verdictsDoc.loading && !verdicts && <div role="status" className="p-4 text-sm text-muted-foreground">Loading verdicts…</div>}
            {verdictsDoc.error && <div role="alert" className="p-4 text-sm text-destructive">{verdictsDoc.error}</div>}
            {verdicts && (
              <div className="space-y-4">
                <MergeActionBar key={String(detail.status_json.completion_id)} specId={specId} projectId={projectId} verdicts={verdicts.verdicts} fetchFn={fetchFn} />
                <VerdictBuckets verdicts={verdicts.verdicts} />
              </div>
            )}
          </>
        )}
        {activeTab === 'report' && (
          <>
            {reportDoc.loading && !reportDoc.data && <div role="status" className="p-4 text-sm text-muted-foreground">Loading report…</div>}
            {reportDoc.error && <div role="alert" className="p-4 text-sm text-destructive">{reportDoc.error}</div>}
            {reportDoc.data && (
              <div data-testid="report-md-content" className="rounded-lg border border-border bg-card p-4">
                <MarkdownBody source={reportDoc.data} rewriteUrl={(url) => scopedArtifactUrl(url, projectId)} />
              </div>
            )}
          </>
        )}
        {activeTab === 'acceptance' && (
          <>
            {acDoc.loading && !acDoc.data && <div role="status" className="p-4 text-sm text-muted-foreground">Loading acceptance ledger…</div>}
            {acDoc.error && <div role="alert" className="p-4 text-sm text-destructive">{acDoc.error}</div>}
            {acDoc.data && (
              <div data-testid="ac-fidelity-content" className="rounded-lg border border-border bg-card p-4">
                <MarkdownBody source={acDoc.data} />
              </div>
            )}
            <EvidenceGallery
              specId={specId}
              projectId={projectId}
              screenshots={detail.artefacts.screenshots?.files ?? []}
              videos={detail.artefacts.videos?.files ?? []}
            />
          </>
        )}
        {activeTab === 'logs' && (
          <TFactoryLogViewer
            specId={specId}
            projectId={projectId}
            wsFactory={wsFactory}
            refreshOn={ended ? runKey : detail}
            ended={ended}
          />
        )}
        {activeTab === 'evidence' && verdictsDoc.error && (
          <div role="alert" className="p-4 text-sm text-destructive">{verdictsDoc.error}</div>
        )}
        {activeTab === 'evidence' && (
          <EvidenceTab
            specId={specId}
            projectId={projectId}
            loading={verdictsAvailable && !verdicts && !verdictsDoc.error}
            evidenceByTest={evidenceByTest}
            screenshots={detail.artefacts.screenshots?.files ?? []}
            videos={detail.artefacts.videos?.files ?? []}
          />
        )}
        {activeTab === 'regression' && (
          <RegressionPanel projectId={projectId ?? detail.project_id} />
        )}
      </div>
    </div>
  );
}
