/**
 * @vitest-environment jsdom
 *
 * #1914: evidence, verdicts and logs follow the run while the page is open.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import '@testing-library/jest-dom/vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';

import '../../../shared/i18n';
import { TFactoryTaskDetail } from '../TFactoryTaskDetail';

class FakeSocket {
  readyState = 0;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onclose: ((ev: CloseEvent) => void) | null = null;
  answer(lines: string[]) {
    act(() => {
      this.readyState = 1;
      this.onopen?.(new Event('open'));
      this.onmessage?.(new MessageEvent('message', {
        data: JSON.stringify({ spec_id: 's', captured_at: 'now', files: { planner: lines } }),
      }));
    });
  }
  close() {
    this.readyState = 3;
  }
  drop() {
    act(() => {
      this.readyState = 3;
      // A browser fires error before an abnormal close.
      this.onerror?.(new Event('error'));
      this.onclose?.(new CloseEvent('close', { code: 1006 }));
    });
  }
}

/** A server whose run the test can change. */
function fakeServer() {
  const server = {
    status: 'evaluating',
    updatedAt: 't1',
    testId: 'first',
    verdictFailures: 0,
    holdVerdicts: false,
    extra: {} as Record<string, unknown>,
    completionId: 'c1',
    reportText: 'report one',
    ledgerText: 'ledger one',
    held: [] as (() => void)[],
    holdDocs: false,
    holdDetail: false,
    detailError: 0,
    verdictsGone: false,
    accepted: 1,
    calls: { detail: 0, verdicts: 0, docs: 0 },
    fetchFn: undefined as unknown as typeof fetch,
  };
  const ok = (body: unknown) => ({ ok: true, status: 200, statusText: 'OK', json: () => Promise.resolve(body) });
  const answer = (url: string): unknown => {
    const fail = (status: number) => ({ ok: false, status, statusText: 'Boom', json: () => Promise.resolve({}) });
    const later = (value: unknown, hold: boolean) =>
      hold ? new Promise((resolve) => server.held.push(() => resolve(value))) : value;
    const md = (text: string) => {
      server.calls.docs += 1;
      return later({ ...ok({}), text: () => Promise.resolve(text) }, server.holdDocs);
    };
    if (url.includes('triage-report')) return md(server.reportText);
    if (url.includes('ac-fidelity')) return md(server.ledgerText);
    if (url.includes('merge')) return ok({ ok: true, dry_run: true, branch: 'b', files: [], argv: [] });
    if (url.includes('verdicts')) {
      server.calls.verdicts += 1;
      if (server.verdictsGone) return fail(404);
      if (server.verdictFailures > 0) {
        server.verdictFailures -= 1;
        return fail(500);
      }
      return later(ok({ verdicts: Array.from({ length: server.accepted }, (_, i) => ({
        test_id: i ? `${server.testId}-${String(i)}` : server.testId, verdict: 'accept', reasons: [],
        evidence_urls: { trace: 'trace.zip' },
      })) }), server.holdVerdicts);
    }
    server.calls.detail += 1;
    if (server.detailError) return fail(server.detailError);
    const missing = { path: '', exists: false };
    return later(ok({
      task_id: 'p:s', project_id: 'p', spec_id: 's',
      status_json: {
        status: server.status, updated_at: server.updatedAt,
        completion_id: server.completionId, ...server.extra,
      },
      artefacts: {
        verdicts: { path: '', exists: true }, triage_report_md: { path: '', exists: true },
        ac_fidelity_md: { path: '', exists: true }, screenshots: missing, videos: missing,
      },
    }), server.holdDetail);
  };
  server.fetchFn = ((url: string) => Promise.resolve(answer(url))) as typeof fetch;
  return server;
}

const tick = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const click = async (tab: string) => {
  fireEvent.click(screen.getByTestId(`tab-${tab}`));
  await tick();
};
async function open(server: ReturnType<typeof fakeServer>, sockets: FakeSocket[] = []) {
  render(
    <TFactoryTaskDetail
      specId="s"
      fetchFn={server.fetchFn}
      pollMs={1000}
      wsFactory={() => {
        const s = new FakeSocket();
        sockets.push(s);
        return s as unknown as WebSocket;
      }}
    />,
  );
  await tick();
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe('TFactoryTaskDetail follows the run (#1914)', () => {
  it('shows per-test evidence without opening Verdicts first', async () => {
    await open(fakeServer());
    await click('evidence');
    expect(screen.getByTestId('evidence-row-first')).toBeInTheDocument();
  });

  it('refetches verdicts and the merge count once the run changed', async () => {
    const server = fakeServer();
    await open(server);
    await click('verdicts');
    await tick(3000);
    expect(server.calls.verdicts).toBe(1); // unchanged run: no refetch
    server.testId = 'second';
    server.updatedAt = 't2';
    await click('status');
    await tick(1000);
    expect(server.calls.verdicts).toBe(2); // badge and merge count, tab closed
    await click('evidence');
    expect(screen.getByTestId('evidence-row-second')).toBeInTheDocument();
  });

  it.each([['report', 'report'], ['acceptance', 'ledger']] as const)(
    'refetches the %s of a changed run when its tab is open, not while closed',
    async (tab, word) => {
      const server = fakeServer();
      await open(server);
      await click(tab);
      expect(screen.getByText(`${word} one`)).toBeInTheDocument();
      server.reportText = 'report two';
      server.ledgerText = 'ledger two';
      server.updatedAt = 't2';
      await tick(1000);
      expect(screen.getByText(`${word} two`)).toBeInTheDocument();
      const docs = server.calls.docs;
      await click('status');
      server.updatedAt = 't3';
      await tick(1000);
      expect(server.calls.docs).toBe(docs);
    },
  );

  it('keeps what is shown when a refetch fails, and retries on the next click', async () => {
    const server = fakeServer();
    await open(server);
    await click('verdicts');
    server.verdictFailures = 1;
    server.testId = 'second';
    server.updatedAt = 't2';
    await tick(1000);
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(screen.getByTestId('merge-btn')).toBeInTheDocument();
    await click('evidence');
    expect(screen.getByTestId('evidence-row-second')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('drops the merge preview when a new result arrives', async () => {
    const server = fakeServer();
    await open(server);
    await click('verdicts');
    fireEvent.click(screen.getByTestId('merge-btn'));
    await tick();
    expect(screen.getByText(/Dry run ·/)).toBeInTheDocument();
    server.completionId = 'c2';
    server.updatedAt = 't2';
    await tick(1000);
    expect(screen.queryByText(/Dry run ·/)).toBeNull();
  });

  it.each([
    { verify_pending: true },
    { handback_delivery: { state: 'retrying' } },
  ])('keeps polling a triaged run with %o', async (extra) => {
    const server = fakeServer();
    server.status = 'triaged';
    server.extra = extra;
    await open(server);
    await tick(2000);
    expect(server.calls.detail).toBe(3);
  });

  it('looks again at a finished run when the page comes back', async () => {
    const server = fakeServer();
    server.status = 'triaged';
    await open(server);
    const state = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });
    await tick();
    server.status = 'evaluating';
    await tick(5000);
    expect(server.calls.detail).toBe(1);
    state.mockReturnValue('visible');
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });
    await tick();
    await tick();
    expect(server.calls.detail).toBe(2);
    await tick(1000);
    expect(server.calls.detail).toBe(3); // running again, so polled again
    state.mockRestore();
  });

  it('tries a failed fetch again when the tab is reopened', async () => {
    const server = fakeServer();
    server.verdictFailures = 1;
    await open(server);
    await click('verdicts');
    expect(screen.getByRole('alert')).toBeInTheDocument();
    await click('status');
    await click('verdicts');
    expect(screen.getByTestId('merge-btn')).toBeInTheDocument();
  });

  it('drops a late answer for an earlier state of the run', async () => {
    const server = fakeServer();
    server.holdVerdicts = true;
    await open(server);
    await click('evidence'); // held, answers "first"
    server.holdVerdicts = false;
    server.testId = 'second';
    server.updatedAt = 't2';
    await tick(1000);
    act(() => { server.held.forEach((answer) => answer()); });
    await tick();
    expect(screen.getByTestId('evidence-row-second')).toBeInTheDocument();
    expect(screen.queryByTestId('evidence-row-first')).toBeNull();
  });

  it('stops polling a finished run, and looks again on a tab click', async () => {
    const server = fakeServer();
    server.status = 'triaged';
    await open(server);
    await tick(5000);
    expect(server.calls.detail).toBe(1);
    server.status = 'evaluating';
    await click('lanes');
    await tick(1000);
    expect(server.calls.detail).toBe(3);
  });

  it('does not poll while the page is hidden', async () => {
    const server = fakeServer();
    await open(server);
    const hidden = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    document.dispatchEvent(new Event('visibilitychange'));
    await tick(5000);
    expect(server.calls.detail).toBe(1);
    hidden.mockRestore();
  });

  it('refreshes the log with the poll and says Live only when new lines arrive', async () => {
    const server = fakeServer();
    const sockets: FakeSocket[] = [];
    await open(server, sockets);
    await click('logs');
    sockets[0].answer(['one']);
    expect(sockets).toHaveLength(1); // opening the tab connects once
    const status = () => screen.getByTestId('ws-status-open');
    expect(status()).not.toHaveTextContent('Live');

    await tick(1000);
    expect(sockets).toHaveLength(2);
    expect(status()).toBeInTheDocument(); // quiet: no "Connecting" flash
    sockets[0].answer(['stale']); // the replaced socket is detached
    expect(screen.queryByText(/stale/)).toBeNull();
    sockets[1].answer(['one', 'two']);
    expect(screen.getByTestId('log-content-planner')).toHaveTextContent('two');
    expect(status()).toHaveTextContent('Live');

    await tick(1000);
    sockets[2].answer(['one', 'two']);
    expect(status()).toHaveTextContent('no new lines');

    server.status = 'triaged';
    await tick(1000);
    sockets[3].answer(['one', 'two', 'done']);
    expect(status()).toHaveTextContent('Run finished');
    await tick(5000);
    expect(sockets).toHaveLength(4);
  });

  it('takes one more snapshot when the run ends while the log socket is connecting', async () => {
    const server = fakeServer();
    const sockets: FakeSocket[] = [];
    await open(server, sockets);
    await click('logs');
    server.status = 'triaged';
    await tick(1000);
    sockets[0].answer(['one']);
    expect(sockets).toHaveLength(2);
    sockets[1].answer(['one', 'done']);
    expect(screen.getByTestId('log-content-planner')).toHaveTextContent('done');
    expect(sockets).toHaveLength(2);
  });

  it('keeps the evidence gallery mounted when verdicts appear', async () => {
    const server = fakeServer();
    server.holdVerdicts = true;
    await open(server);
    await click('evidence');
    const panel = screen.getByTestId('evidence-panel');
    expect(screen.getByText('Loading evidence…')).toBeInTheDocument();
    expect(screen.queryByTestId('evidence-empty')).toBeNull();
    act(() => { server.held[0](); });
    await tick();
    expect(screen.getByTestId('evidence-row-first')).toBeInTheDocument();
    expect(screen.getByTestId('evidence-panel')).toBe(panel);
  });

  it('leaves a socket that has no snapshot yet, then refreshes after it', async () => {
    const server = fakeServer();
    const sockets: FakeSocket[] = [];
    await open(server, sockets);
    await click('logs');
    sockets[0].readyState = 1; // accepted, snapshot still on its way
    await tick(3000);
    expect(sockets).toHaveLength(1);
    sockets[0].answer(['one']);
    expect(sockets).toHaveLength(2);
  });

  it('drops Live when no further snapshot arrives', async () => {
    const server = fakeServer();
    const sockets: FakeSocket[] = [];
    await open(server, sockets);
    await click('logs');
    sockets[0].answer(['one']);
    await tick(1000);
    sockets[1].answer(['one', 'two']);
    expect(screen.getByTestId('ws-status-open')).toHaveTextContent('Live');
    await tick(15_000);
    expect(screen.getByTestId('ws-status-open')).toHaveTextContent('no new lines');
  });

  it('connects a finished run once, and reconnects a dropped log when the run changed', async () => {
    const server = fakeServer();
    server.status = 'triaged';
    const sockets: FakeSocket[] = [];
    await open(server, sockets);
    await click('logs');
    sockets[0].answer(['one']);
    await tick();
    expect(sockets).toHaveLength(1);
    sockets[0].drop();
    await tick(60_000);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText('Connection closed')).toBeInTheDocument();
    await click('logs'); // same run: nothing new to read
    expect(sockets).toHaveLength(1);
    server.updatedAt = 't2';
    await click('logs');
    expect(sockets).toHaveLength(2);
  });

  it('does not reconnect a dropped log while the page is hidden', async () => {
    const server = fakeServer();
    const sockets: FakeSocket[] = [];
    await open(server, sockets);
    await click('logs');
    sockets[0].answer(['one']);
    const state = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });
    await tick();
    sockets[0].drop();
    await tick(60_000);
    expect(sockets).toHaveLength(1);
    state.mockReturnValue('visible');
    act(() => { document.dispatchEvent(new Event('visibilitychange')); });
    await tick();
    await tick();
    expect(sockets).toHaveLength(2);
    state.mockRestore();
  });

  it('drops a detail answer older than the one shown', async () => {
    const server = fakeServer();
    await open(server);
    server.holdDetail = true;
    await tick(1000); // still running
    server.status = 'triaged';
    server.updatedAt = 't2';
    await tick(1000); // ended
    server.holdDetail = false;
    const [older, newer] = server.held;
    act(() => { newer(); });
    await tick();
    await tick();
    act(() => { older(); });
    await tick();
    const calls = server.calls.detail;
    await tick(3000);
    expect(server.calls.detail).toBe(calls); // still ended
  });

  it('drops a document answer that arrives after its tab closed and the run moved on', async () => {
    const server = fakeServer();
    await open(server);
    server.holdDocs = true;
    await click('report');
    await click('status');
    server.updatedAt = 't2';
    await tick(1000);
    act(() => { server.held[0](); });
    await tick();
    await click('report');
    expect(screen.queryByText('report one')).toBeNull();
  });

  it.each([404, 500])('does not poll after a first load that fails with %i, and can retry', async (status) => {
    const server = fakeServer();
    server.detailError = status;
    await open(server);
    await tick(10_000);
    expect(server.calls.detail).toBe(1);
    server.detailError = 0;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await tick();
    expect(screen.getByTestId('tab-status')).toBeInTheDocument();
  });

  it('shows the new merge count, and drops verdicts that are gone (404)', async () => {
    const server = fakeServer();
    await open(server);
    await click('verdicts');
    expect(screen.getByTestId('merge-btn')).toHaveTextContent('1 accepted');
    server.accepted = 2;
    server.updatedAt = 't2';
    await tick(1000);
    expect(screen.getByTestId('merge-btn')).toHaveTextContent('2 accepted');
    expect(screen.getByTestId('tab-verdicts')).toHaveTextContent('2');
    server.verdictsGone = true;
    server.updatedAt = 't3';
    await tick(1000);
    expect(screen.queryByTestId('merge-btn')).toBeNull();
    expect(screen.getByRole('alert')).toHaveTextContent('No verdicts yet');
  });

  it('makes no reconnect attempt once the page is hidden, and keeps no Live over a drop', async () => {
    const server = fakeServer();
    const sockets: FakeSocket[] = [];
    await open(server, sockets);
    await click('logs');
    sockets[0].answer(['one']);
    await tick(1000);
    sockets[1].answer(['one', 'two']);
    expect(screen.getByText('Live')).toBeInTheDocument();
    sockets[1].drop();
    await tick(1000);
    act(() => {
      sockets[2].readyState = 1;
      sockets[2].onopen?.(new Event('open'));
    });
    expect(screen.queryByText('Live')).toBeNull();

    sockets[2].drop();
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    act(() => void document.dispatchEvent(new Event('visibilitychange')));
    await tick(60_000);
    expect(sockets).toHaveLength(3);
    // Parked by the backoff timer: no spinner or alert left behind.
    expect(screen.getByText('Connection closed')).toBeInTheDocument();
    visibility.mockRestore();
  });
});
