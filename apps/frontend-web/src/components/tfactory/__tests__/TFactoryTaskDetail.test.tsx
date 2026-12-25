/**
 * @vitest-environment jsdom
 *
 * Tests for <TFactoryTaskDetail> — Task 10 (#11) commit 3.
 *
 * Uses a URL-aware fetchFn mock so a single test can stub multiple
 * endpoints (detail + verdicts + report) and verify lazy-load
 * behaviour.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import '@testing-library/jest-dom/vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';

import { TFactoryTaskDetail, statusSeverity } from '../TFactoryTaskDetail';

beforeEach(() => {
  localStorage.setItem('tfactory-token', 'test-token');
});

// ── statusSeverity unit ───────────────────────────────────────────────

describe('statusSeverity', () => {
  it.each([
    ['stalled', 'destructive'],
    ['stuck', 'destructive'],
    ['triager_failed', 'destructive'],
    ['triaged', 'success'],
    ['generating', 'info'],
    ['replan_needed', 'warning'],
    ['triaged_empty', 'muted'],
  ])('maps %s → %s', (status, expected) => {
    expect(statusSeverity(status)).toBe(expected);
  });

  it('null status → muted', () => {
    expect(statusSeverity(null)).toBe('muted');
  });

  // #1706: only a triaged run the envelope calls a failure is destructive.
  it.each([
    ['triaged', 'failure', 'destructive'],
    ['triaged', 'success', 'success'],
    ['triaged', undefined, 'success'],
    ['triaged_empty', 'empty', 'muted'],
  ])('maps %s with outcome %s → %s', (status, outcome, expected) => {
    expect(statusSeverity(status, outcome)).toBe(expected);
  });
});

// ── URL-aware fetch helper ────────────────────────────────────────────

interface UrlResponse {
  ok?: boolean;
  status?: number;
  statusText?: string;
  jsonBody?: unknown;
  textBody?: string;
}

function makeUrlAwareFetch(routes: Record<string, UrlResponse>): typeof fetch {
  return vi.fn().mockImplementation(async (input: RequestInfo) => {
    const url = typeof input === 'string' ? input : input.url;
    // Find first registered route that matches as substring
    let match: UrlResponse | undefined;
    for (const key of Object.keys(routes)) {
      if (url.endsWith(key) || url === key) {
        match = routes[key];
        break;
      }
    }
    const opts: UrlResponse = match ?? { ok: false, status: 404, statusText: 'Not Found' };
    return {
      ok: opts.ok ?? true,
      status: opts.status ?? 200,
      statusText: opts.statusText ?? 'OK',
      json: async () => opts.jsonBody,
      text: async () => opts.textBody ?? '',
    };
  }) as unknown as typeof fetch;
}

const sampleDetail = (overrides: Partial<{
  status: string;
  verdictsExists: boolean;
  reportExists: boolean;
  acFidelityExists: boolean;
  screenshots: string[];
  videos: string[];
}> = {}) => ({
  task_id: 'spec-x',
  project_id: 'demo',
  spec_id: 'spec-x',
  status_json: { status: overrides.status ?? 'triaged' },
  artefacts: {
    test_plan: { path: 'test_plan.json', exists: true },
    verdicts: { path: 'findings/verdicts.json', exists: overrides.verdictsExists ?? true },
    triage_report_json: { path: 'findings/triage_report.json', exists: true },
    triage_report_md: { path: 'findings/triage_report.md', exists: overrides.reportExists ?? true },
    pr_comment_body: { path: 'findings/pr_comment_body.md', exists: false },
    ac_fidelity_json: { path: 'findings/ac_fidelity.json', exists: overrides.acFidelityExists ?? true },
    ac_fidelity_md: { path: 'findings/ac_fidelity.md', exists: overrides.acFidelityExists ?? true },
    screenshots: {
      path: 'findings/screenshots',
      exists: (overrides.screenshots ?? ['root-page-title.png']).length > 0,
      files: overrides.screenshots ?? ['root-page-title.png'],
    },
    videos: {
      path: 'findings/videos',
      exists: (overrides.videos ?? ['ping-button.webm']).length > 0,
      files: overrides.videos ?? ['ping-button.webm'],
    },
  },
});

// ── Initial fetch / loading / error ───────────────────────────────────

describe('<TFactoryTaskDetail> initial fetch', () => {
  it('shows loading state before detail resolves', () => {
    const fetchFn = vi.fn().mockReturnValue(
      new Promise(() => { /* never resolves */ }),
    ) as unknown as typeof fetch;
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.getByText(/Loading task/i)).toBeInTheDocument();
  });

  it('renders header + tabs after detail resolves', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail() },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);

    await waitFor(() =>
      expect(screen.getByTestId('tfactory-task-detail')).toBeInTheDocument(),
    );
    expect(screen.getByRole('heading', { name: 'spec-x' })).toBeInTheDocument();
    expect(screen.getByTestId('tab-status')).toBeInTheDocument();
    expect(screen.getByTestId('tab-lanes')).toBeInTheDocument();
    expect(screen.getByTestId('tab-verdicts')).toBeInTheDocument();
    expect(screen.getByTestId('tab-report')).toBeInTheDocument();
    expect(screen.getByTestId('tab-logs')).toBeInTheDocument();
  });

  it('shows alert when detail fetch returns 500', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': {
        ok: false, status: 500, statusText: 'Internal Server Error',
        jsonBody: { detail: 'database down' },
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => expect(screen.getByRole('alert')).toBeInTheDocument());
    expect(screen.getByText(/database down/)).toBeInTheDocument();
  });
});

// ── Default tab: Status ──────────────────────────────────────────────

describe('<TFactoryTaskDetail> status tab', () => {
  it('is the default active tab and shows status_json', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ status: 'triaged' }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() =>
      expect(screen.getByTestId('panel-status')).toBeInTheDocument(),
    );
    expect(screen.getByTestId('tab-status')).toHaveAttribute('data-active', 'true');
    // JSON pretty-printed in the panel
    expect(screen.getByTestId('panel-status').textContent).toMatch(/triaged/);
  });

  it('says that a correction did not reach AIFactory (#1903)', async () => {
    const detail = sampleDetail();
    const jsonBody = {
      ...detail,
      status_json: { ...detail.status_json, handback_delivery: { state: 'failed', reason: 'HTTP 422: no triage' } },
    };
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={makeUrlAwareFetch({ '/spec-x': { jsonBody } })} />);
    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/Correction not delivered.*HTTP 422/));
  });

  it.each([
    ['retrying', true],
    ['sent', false],
  ])('warns about a %s hand-back only while AIFactory lacks it (#1903)', async (state, warns) => {
    const detail = sampleDetail();
    const jsonBody = {
      ...detail,
      status_json: { ...detail.status_json, handback_delivery: { state, reason: '' } },
    };
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={makeUrlAwareFetch({ '/spec-x': { jsonBody } })} />);
    await waitFor(() => expect(screen.getByTestId('status-panel')).toBeTruthy());
    expect(screen.queryByRole('alert') !== null).toBe(warns);
  });
});

// ── Lanes tab ────────────────────────────────────────────────────────

describe('<TFactoryTaskDetail> lanes tab', () => {
  it('shows a triaged run with outcome failure as failed (#1706)', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: { ...sampleDetail({ status: 'triaged' }), outcome: 'failure' } },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    const header = (await screen.findByRole('heading', { name: 'spec-x' })).parentElement!;
    expect(within(header).getByText('triaged')).toHaveClass('text-destructive');

    fireEvent.click(screen.getByTestId('tab-lanes'));
    expect(screen.getByTestId('lane-card-unit')).toHaveAttribute('data-lane-state', 'failure');
  });

  it('switches to lanes tab and renders the grid with unit status', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ status: 'triaged' }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-lanes'));

    fireEvent.click(screen.getByTestId('tab-lanes'));
    expect(screen.getByTestId('lane-status-grid')).toBeInTheDocument();
    expect(screen.getByTestId('lane-card-unit')).toHaveAttribute(
      'data-lane-state', 'success',
    );
    // The browser lane has no result data here; LaneStatusGrid reports
    // pending/no-work lanes as "idle" (the old "placeholder" state is gone).
    expect(screen.getByTestId('lane-card-browser')).toHaveAttribute(
      'data-lane-state', 'idle',
    );
  });
});

// ── Verdicts tab (lazy load) ─────────────────────────────────────────

describe('<TFactoryTaskDetail> verdicts tab', () => {
  it('fetches verdicts lazily on tab open', async () => {
    const verdictsBody = {
      evaluator_version: 'task7-commit5',
      mode: 'initial',
      generated_at: '2026-05-28T00:00:00+00:00',
      verdicts: [
        {
          test_id: 't0', test_file: 'tests/test_0.py',
          verdict: 'accept', reasons: ['ok'],
          signals_summary: {
            coverage_delta_pct: 5.5, stability: 'stable', mutation: 'killed',
          },
        },
        {
          test_id: 't1', test_file: 'tests/test_1.py',
          verdict: 'reject', reasons: ['bad'],
          signals_summary: {
            coverage_delta_pct: 0, stability: 'stable', mutation: 'survived',
          },
        },
      ],
    };
    const fetchFn = makeUrlAwareFetch({
      // A running task: a tab click on a finished one also refetches the detail.
      '/spec-x': { jsonBody: sampleDetail({ status: 'evaluating' }) },
      '/spec-x/verdicts.json': { jsonBody: verdictsBody },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-verdicts'));

    // Verdicts NOT requested yet
    expect((fetchFn as ReturnType<typeof vi.fn>).mock.calls.length).toBe(1);

    fireEvent.click(screen.getByTestId('tab-verdicts'));

    await waitFor(() => screen.getByTestId('verdict-table'));
    expect(screen.getByTestId('verdict-row-t0')).toBeInTheDocument();
    expect(screen.getByTestId('verdict-row-t1')).toBeInTheDocument();
    // Now 2 fetches total
    expect((fetchFn as ReturnType<typeof vi.fn>).mock.calls.length).toBe(2);
  });

  it('disables Verdicts tab when artefact is absent', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: false }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-verdicts'));
    expect(screen.getByTestId('tab-verdicts')).toBeDisabled();
  });

  it('shows friendly 404 message when verdicts endpoint returns 404', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail() },
      '/spec-x/verdicts.json': {
        ok: false, status: 404, statusText: 'Not Found',
        jsonBody: { detail: 'artefact not found' },
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-verdicts'));
    fireEvent.click(screen.getByTestId('tab-verdicts'));
    await waitFor(() =>
      expect(screen.getByRole('alert')).toBeInTheDocument(),
    );
    expect(screen.getByText(/hasn't reached the Evaluator/i)).toBeInTheDocument();
  });
});

// ── Report tab (lazy load) ───────────────────────────────────────────

describe('<TFactoryTaskDetail> report tab', () => {
  it('scopes report artifact links to the selected project', async () => {
    const md = '[screenshot](/api/tfactory/tasks/spec-x/evidence/ac1/screenshots/1.png)';
    const fetchFn = makeUrlAwareFetch({
      '/spec-x?project_id=demo': { jsonBody: sampleDetail() },
      '/spec-x/triage-report.md?project_id=demo': { textBody: md },
    });
    render(<TFactoryTaskDetail specId="spec-x" projectId="demo" fetchFn={fetchFn} />);
    fireEvent.click(await screen.findByTestId('tab-report'));
    const link = await screen.findByRole('link', { name: 'screenshot' });
    expect(link).toHaveAttribute('href', '/api/tfactory/tasks/spec-x/evidence/ac1/screenshots/1.png?project_id=demo');
  });

  it('lazy-fetches the markdown and renders it on tab open', async () => {
    const md = '# Triage Report\n\nLooks good.\n';
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail() },
      '/spec-x/triage-report.md': { textBody: md },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-report'));

    fireEvent.click(screen.getByTestId('tab-report'));
    await waitFor(() => screen.getByTestId('report-md-content'));
    // The report is now rendered as markdown (MarkdownBody), not a raw <pre>
    // dump — so the heading "#" is gone and a real <h1> carries the text.
    const panel = screen.getByTestId('report-md-content');
    expect(panel.textContent).toContain('Triage Report');
    expect(panel.textContent).toContain('Looks good.');
    expect(panel.querySelector('h1')?.textContent).toBe('Triage Report');
  });

  it('disables Report tab when triage_report_md artefact is absent', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ reportExists: false }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-report'));
    expect(screen.getByTestId('tab-report')).toBeDisabled();
  });

  it('shows friendly 404 message when report endpoint returns 404', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail() },
      '/spec-x/triage-report.md': {
        ok: false, status: 404, statusText: 'Not Found',
        jsonBody: { detail: 'artefact not found' },
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-report'));
    fireEvent.click(screen.getByTestId('tab-report'));
    await waitFor(() =>
      expect(screen.getByRole('alert')).toBeInTheDocument(),
    );
    expect(screen.getByText(/hasn't reached the Triager/i)).toBeInTheDocument();
  });

  it('does not refetch report on subsequent tab opens', async () => {
    const fetchFn = makeUrlAwareFetch({
      // A running task: a tab click on a finished one also refetches the detail.
      '/spec-x': { jsonBody: sampleDetail({ status: 'evaluating' }) },
      '/spec-x/triage-report.md': { textBody: '# Report\n' },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-report'));

    // First open
    fireEvent.click(screen.getByTestId('tab-report'));
    await waitFor(() => screen.getByTestId('report-md-content'));
    const callsAfterFirst = (fetchFn as ReturnType<typeof vi.fn>).mock.calls.length;

    // Navigate away + back
    fireEvent.click(screen.getByTestId('tab-status'));
    fireEvent.click(screen.getByTestId('tab-report'));
    // No additional fetch — cached
    expect((fetchFn as ReturnType<typeof vi.fn>).mock.calls.length).toBe(callsAfterFirst);
  });
});

// ── Acceptance tab (AC-fidelity ledger, lazy load) ───────────────────

describe('<TFactoryTaskDetail> acceptance tab', () => {
  it('lazy-fetches the AC-fidelity ledger and renders it on tab open', async () => {
    const md = '# Acceptance-criteria fidelity\n\nVerified 5/5 acceptance criteria.\n';
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail() },
      '/spec-x/ac-fidelity.md': { textBody: md },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-acceptance'));

    fireEvent.click(screen.getByTestId('tab-acceptance'));
    await waitFor(() => screen.getByTestId('ac-fidelity-content'));
    const panel = screen.getByTestId('ac-fidelity-content');
    expect(panel.textContent).toContain('Verified 5/5 acceptance criteria');
    expect(panel.querySelector('h1')?.textContent).toBe('Acceptance-criteria fidelity');
  });

  it('disables Acceptance tab when ac_fidelity_md artefact is absent', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ acFidelityExists: false }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-acceptance'));
    expect(screen.getByTestId('tab-acceptance')).toBeDisabled();
  });

  it('shows friendly 404 message when the ledger endpoint returns 404', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail() },
      '/spec-x/ac-fidelity.md': {
        ok: false, status: 404, statusText: 'Not Found',
        jsonBody: { detail: 'artefact not found' },
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-acceptance'));
    fireEvent.click(screen.getByTestId('tab-acceptance'));
    await waitFor(() =>
      expect(screen.getByRole('alert')).toBeInTheDocument(),
    );
    expect(screen.getByText(/hasn't reached the Triager/i)).toBeInTheDocument();
  });

  it('renders the screenshot + recording gallery with correct media URLs', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({
        screenshots: ['root-page-title.png', 'ping-result.png'],
        videos: ['ping-button.webm'],
      }) },
      '/spec-x/ac-fidelity.md': { textBody: '# Acceptance-criteria fidelity\n\nVerified 5/5.\n' },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-acceptance'));
    fireEvent.click(screen.getByTestId('tab-acceptance'));
    await waitFor(() => screen.getByTestId('evidence-gallery'));

    const shot = screen.getByTestId('evidence-shot-root-page-title.png') as HTMLImageElement;
    expect(shot.getAttribute('src')).toBe('/api/tfactory/tasks/spec-x/screenshots/root-page-title.png');
    const video = screen.getByTestId('evidence-video-ping-button.webm') as HTMLVideoElement;
    expect(video.getAttribute('src')).toBe('/api/tfactory/tasks/spec-x/videos/ping-button.webm');
    expect(screen.getByText('Screenshots (2)')).toBeInTheDocument();
    expect(screen.getByText('Recordings (1)')).toBeInTheDocument();
  });

  it('shows the empty-gallery note when no media was captured', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ screenshots: [], videos: [] }) },
      '/spec-x/ac-fidelity.md': { textBody: '# AC fidelity\n' },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-acceptance'));
    fireEvent.click(screen.getByTestId('tab-acceptance'));
    await waitFor(() => screen.getByTestId('evidence-gallery-empty'));
  });
});

// ── Tab active state semantics ───────────────────────────────────────

describe('<TFactoryTaskDetail> tab active state', () => {
  it('updates aria-selected as tabs change', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail() },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-lanes'));

    expect(screen.getByTestId('tab-status')).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('tab-lanes')).toHaveAttribute('aria-selected', 'false');

    fireEvent.click(screen.getByTestId('tab-lanes'));
    expect(screen.getByTestId('tab-lanes')).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('tab-status')).toHaveAttribute('aria-selected', 'false');
  });
});

// ── Evidence tab (Task 16 / #32) ─────────────────────────────────────

/**
 * Verdict body with evidence_urls populated for one test.
 */
const sampleVerdictsWithEvidence = (specId: string, testId: string) => ({
  evaluator_version: 'task7-commit5',
  mode: 'initial',
  generated_at: '2026-05-29T00:00:00+00:00',
  verdicts: [
    {
      test_id: testId,
      test_file: `tests/e2e/${testId}.spec.ts`,
      verdict: 'accept',
      reasons: ['coverage +5%'],
      evidence_urls: {
        screenshots: [
          `/api/tfactory/tasks/${specId}/evidence/${testId}/screenshots/0001.png`,
        ],
        video: `/api/tfactory/tasks/${specId}/evidence/${testId}/video.webm`,
        trace: `/api/tfactory/tasks/${specId}/evidence/${testId}/trace.zip`,
        network: `/api/tfactory/tasks/${specId}/evidence/${testId}/network.har`,
      },
    },
  ],
});

describe('<TFactoryTaskDetail> evidence tab (Task 16)', () => {
  it('keeps one project_id on prequalified evidence URLs', async () => {
    const verdicts = sampleVerdictsWithEvidence('spec-x', 'ac1-login');
    verdicts.verdicts[0].evidence_urls.screenshots[0] += '?project_id=demo';
    const fetchFn = makeUrlAwareFetch({
      '/spec-x?project_id=demo': { jsonBody: sampleDetail() },
      '/spec-x/verdicts.json?project_id=demo': { jsonBody: verdicts },
    });
    render(<TFactoryTaskDetail specId="spec-x" projectId="demo" fetchFn={fetchFn} />);
    fireEvent.click(await screen.findByTestId('tab-verdicts'));
    await screen.findByTestId('verdict-table');
    fireEvent.click(screen.getByTestId('tab-evidence'));
    const image = await screen.findByTestId('evidence-screenshot-img-0001.png?project_id=demo');
    expect(image).toHaveAttribute('src', '/api/tfactory/tasks/spec-x/evidence/ac1-login/screenshots/0001.png?project_id=demo');
  });

  it('renders Evidence tab button when verdicts artefact exists', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: true }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-evidence'));
    expect(screen.getByTestId('tab-evidence')).toBeInTheDocument();
  });

  it('disables Evidence tab when no verdicts AND no browser media exist', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: false, screenshots: [], videos: [] }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-evidence'));
    expect(screen.getByTestId('tab-evidence')).toBeDisabled();
  });

  it('enables Evidence tab when browser media exist even without verdicts', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: false, screenshots: ['s.png'], videos: [] }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-evidence'));
    expect(screen.getByTestId('tab-evidence')).not.toBeDisabled();
  });

  it('shows empty message when no verdicts and no browser media', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: true, screenshots: [], videos: [] }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-evidence'));

    fireEvent.click(screen.getByTestId('tab-evidence'));
    await waitFor(() => screen.getByTestId('evidence-empty'));
    expect(screen.getByTestId('evidence-empty')).toBeInTheDocument();
  });

  it('shows the browser-media gallery in the Evidence tab', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: true, screenshots: ['root.png'], videos: ['ping.webm'] }) },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-evidence'));
    fireEvent.click(screen.getByTestId('tab-evidence'));
    await waitFor(() => screen.getByTestId('evidence-gallery'));
    expect(screen.getByTestId('evidence-shot-root.png')).toBeInTheDocument();
    expect(screen.getByTestId('evidence-video-ping.webm')).toBeInTheDocument();
  });

  it('shows evidence panel after verdicts with evidence_urls are loaded', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: true }) },
      '/spec-x/verdicts.json': {
        jsonBody: sampleVerdictsWithEvidence('spec-x', 'ac1-login'),
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-verdicts'));

    // Load verdicts first (populates evidence state)
    fireEvent.click(screen.getByTestId('tab-verdicts'));
    await waitFor(() => screen.getByTestId('verdict-table'));

    // Now switch to evidence tab
    fireEvent.click(screen.getByTestId('tab-evidence'));
    await waitFor(() => screen.getByTestId('evidence-panel'));
    expect(screen.getByTestId('evidence-row-ac1-login')).toBeInTheDocument();
  });

  it('renders screenshot thumbnail img tag', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: true }) },
      '/spec-x/verdicts.json': {
        jsonBody: sampleVerdictsWithEvidence('spec-x', 'ac1-login'),
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-verdicts'));

    fireEvent.click(screen.getByTestId('tab-verdicts'));
    await waitFor(() => screen.getByTestId('verdict-table'));
    fireEvent.click(screen.getByTestId('tab-evidence'));
    await waitFor(() => screen.getByTestId('evidence-screenshots'));

    const img = screen.getByTestId('evidence-screenshot-img-0001.png');
    expect(img.tagName).toBe('IMG');
    expect((img as HTMLImageElement).src).toContain('evidence/ac1-login/screenshots/0001.png');
  });

  it('renders video player element', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: true }) },
      '/spec-x/verdicts.json': {
        jsonBody: sampleVerdictsWithEvidence('spec-x', 'ac1-login'),
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-verdicts'));

    fireEvent.click(screen.getByTestId('tab-verdicts'));
    await waitFor(() => screen.getByTestId('verdict-table'));
    fireEvent.click(screen.getByTestId('tab-evidence'));
    await waitFor(() => screen.getByTestId('evidence-video'));

    const videoEl = screen.getByTestId('evidence-video-player');
    expect(videoEl.tagName).toBe('VIDEO');
    expect((videoEl as HTMLVideoElement).src).toContain('evidence/ac1-login/video.webm');
  });

  it('renders trace.zip download link', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: true }) },
      '/spec-x/verdicts.json': {
        jsonBody: sampleVerdictsWithEvidence('spec-x', 'ac1-login'),
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-verdicts'));

    fireEvent.click(screen.getByTestId('tab-verdicts'));
    await waitFor(() => screen.getByTestId('verdict-table'));
    fireEvent.click(screen.getByTestId('tab-evidence'));
    await waitFor(() => screen.getByTestId('evidence-trace-download'));

    const link = screen.getByTestId('evidence-trace-download') as HTMLAnchorElement;
    expect(link.href).toContain('evidence/ac1-login/trace.zip');
    expect(link.getAttribute('download')).not.toBeNull();
  });

  it('renders network.har download link', async () => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: true }) },
      '/spec-x/verdicts.json': {
        jsonBody: sampleVerdictsWithEvidence('spec-x', 'ac1-login'),
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-verdicts'));

    fireEvent.click(screen.getByTestId('tab-verdicts'));
    await waitFor(() => screen.getByTestId('verdict-table'));
    fireEvent.click(screen.getByTestId('tab-evidence'));
    await waitFor(() => screen.getByTestId('evidence-har-download'));

    const link = screen.getByTestId('evidence-har-download') as HTMLAnchorElement;
    expect(link.href).toContain('evidence/ac1-login/network.har');
  });

  it('shows evidence-empty when verdicts have no evidence_urls', async () => {
    const verdictsNoEvidence = {
      evaluator_version: 'task7-commit5',
      mode: 'initial',
      generated_at: '2026-05-29T00:00:00+00:00',
      verdicts: [
        {
          test_id: 'ac1-login',
          test_file: 'tests/e2e/ac1.spec.ts',
          verdict: 'accept',
          reasons: ['ok'],
          // No evidence_urls field
        },
      ],
    };
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail({ verdictsExists: true, screenshots: [], videos: [] }) },
      '/spec-x/verdicts.json': { jsonBody: verdictsNoEvidence },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    await waitFor(() => screen.getByTestId('tab-verdicts'));

    fireEvent.click(screen.getByTestId('tab-verdicts'));
    await waitFor(() => screen.getByTestId('verdict-table'));
    fireEvent.click(screen.getByTestId('tab-evidence'));
    await waitFor(() => screen.getByTestId('evidence-empty'));
    expect(screen.getByTestId('evidence-empty')).toBeInTheDocument();
  });
});

// #1913: the merge result says when nothing left the server.
describe('<TFactoryTaskDetail> merge result', () => {
  it.each([
    [{ pushed: false, unchanged: false }, /local commit only, not pushed/],
    [{ pushed: false, unchanged: true }, /already on the branch, nothing new/],
  ])('shows %o', async (flags, text) => {
    const fetchFn = makeUrlAwareFetch({
      '/spec-x': { jsonBody: sampleDetail() },
      '/spec-x/verdicts.json': { jsonBody: { verdicts: [{ test_id: 't1', verdict: 'accept' }] } },
      '/spec-x/merge': {
        jsonBody: {
          ok: true, dry_run: false, branch: 'feat/x', files: ['tests/test_x.py'],
          committed_paths: [], commit_sha: '', argv: [], error: '', ...flags,
        },
      },
    });
    render(<TFactoryTaskDetail specId="spec-x" fetchFn={fetchFn} />);
    fireEvent.click(await screen.findByTestId('tab-verdicts'));
    fireEvent.click(await screen.findByTestId('merge-btn'));
    expect(await screen.findByText(text)).toBeInTheDocument();
  });
});
