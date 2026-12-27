/** #1960: what the Auto Fix button heard for one issue must not show on the next. */
import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { IssueDetail } from './IssueDetail';
import { useAutoFix } from '../hooks/useAutoFix';
import type { IssueDetailProps } from '../types';

const issue = (number: number) =>
  ({
    number,
    title: `Issue ${number}`,
    body: '',
    state: 'open',
    labels: [{ id: 1, name: 'auto-fix', color: '000000' }],
    assignees: [],
    author: { login: 'a' },
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-01T00:00:00Z',
    commentsCount: 0,
    url: '',
    htmlUrl: '',
    repoFullName: 'o/r',
  }) as unknown as IssueDetailProps['issue'];

describe('IssueDetail Auto Fix button', () => {
  it.each([
    ['onAutoFixComplete', { issueNumber: 1 }, 'Spec created from issue'],
    ['onAutoFixError', { issueNumber: 1, error: 'needs delegation' }, 'needs delegation'],
  ])('starts clean on another issue after %s', (event, payload, shown) => {
    const heard: Record<string, (p: string, d: unknown) => void> = {};
    const on = (name: string) => (cb: (p: string, d: unknown) => void) => {
      heard[name] = cb;
      return () => {};
    };
    Object.assign(window, {
      API: {
        github: {
          onAutoFixProgress: on('onAutoFixProgress'),
          onAutoFixComplete: on('onAutoFixComplete'),
          onAutoFixError: on('onAutoFixError'),
        },
      },
    });
    const view = (n: number) => (
      <IssueDetail
        issue={issue(n)}
        onInvestigate={() => {}}
        investigationResult={null}
        onViewTask={() => {}}
        projectId="p1"
        autoFixConfig={{ enabled: true, labels: ['auto-fix'] } as IssueDetailProps['autoFixConfig']}
      />
    );
    const { rerender } = render(view(1));
    act(() => heard[event]('p1', payload));
    expect(screen.getByText(shown)).toBeInTheDocument();

    rerender(view(2));
    expect(screen.queryByText(shown)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /auto ?fix/i })).toBeInTheDocument();
  });
});

const listeners = () => () => () => {};
const show = (queueItem: unknown) =>
  render(
    <IssueDetail
      issue={issue(1)}
      onInvestigate={() => {}}
      investigationResult={null}
      onViewTask={() => {}}
      projectId="p1"
      autoFixConfig={{ enabled: true, labels: [] } as unknown as IssueDetailProps['autoFixConfig']}
      autoFixQueueItem={queueItem as IssueDetailProps['autoFixQueueItem']}
    />,
  );

describe('Auto Fix button and the queue', () => {
  const github = () => ({
    onAutoFixProgress: listeners(),
    onAutoFixComplete: listeners(),
    onAutoFixError: listeners(),
    startAutoFix: vi.fn(),
  });

  it.each(['delegated', 'in_review', 'declined'])('offers no start and no spinner for %s', (status) => {
    Object.assign(window, { API: { github: github() } });
    show({ issueNumber: 1, status });
    expect(screen.getByText('Spec created from issue')).toBeInTheDocument();
    expect(screen.queryByText('Processing...')).not.toBeInTheDocument();
  });

  it('shows a running retry, with nothing left to click', () => {
    const api = github();
    Object.assign(window, { API: { github: api } });
    show({ issueNumber: 1, status: 'failed', error: 'planner failed' });
    fireEvent.click(screen.getByRole('button', { name: /retry auto fix/i }));
    expect(screen.getByText('Processing...')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /auto ?fix/i })).not.toBeInTheDocument();
    expect(api.startAutoFix).toHaveBeenCalledTimes(1);
  });

  it('keeps the old error away when a retry reports progress', () => {
    let report: (p: string, d: unknown) => void = () => {};
    const api = {
      ...github(),
      onAutoFixProgress: (cb: (p: string, d: unknown) => void) => {
        report = cb;
        return () => {};
      },
    };
    Object.assign(window, { API: { github: api } });
    show({ issueNumber: 1, status: 'failed', error: 'planner failed' });
    fireEvent.click(screen.getByRole('button', { name: /retry auto fix/i }));
    act(() => report('p1', { issueNumber: 1, progress: 10, message: 'Planning' }));
    expect(screen.getByText('Planning')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /retry auto fix/i })).not.toBeInTheDocument();
  });

  it('reloads the queue after a failure', async () => {
    let fail: (p: string) => void = () => {};
    const getAutoFixQueue = vi.fn().mockResolvedValue([]);
    Object.assign(window, {
      API: {
        github: {
          ...github(),
          onAutoFixError: (cb: (p: string) => void) => {
            fail = cb;
            return () => {};
          },
          onBatchProgress: listeners(),
          onBatchComplete: listeners(),
          onBatchError: listeners(),
          getAutoFixConfig: vi.fn().mockResolvedValue(null),
          getAutoFixQueue,
          getBatches: vi.fn().mockResolvedValue([]),
        },
      },
    });
    renderHook(() => useAutoFix('p1'));
    await waitFor(() => expect(getAutoFixQueue).toHaveBeenCalledTimes(1));
    act(() => fail('p1'));
    await waitFor(() => expect(getAutoFixQueue).toHaveBeenCalledTimes(2));
  });
});
