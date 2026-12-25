/** #1942: a handed-over spec can be deleted from its page; a refusal is shown. */
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { TFactoryPortal } from '../TFactoryPortal';

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
const task = { task_id: 'p1:s1', project_id: 'p1', spec_id: 's1', status: 'triaged', phase: null, updated_at: '2026-01-01T00:00:00Z' };
const detail = { spec_id: 's1', project_id: 'p1', status_json: { status: 'triaged' }, artefacts: {} };

function server(onDelete: () => Response) {
  let tasks = [task];
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (init?.method === 'DELETE') {
      const answer = onDelete();
      if (answer.ok) tasks = [];
      return answer;
    }
    if (url.includes('/tasks/s1')) return json(detail);
    return json({ tasks, count: tasks.length });
  });
}

async function confirmDelete(fetchFn: typeof fetch) {
  render(<TFactoryPortal fetchFn={fetchFn} />);
  fireEvent.click((await screen.findAllByText('s1'))[0]);
  fireEvent.click(await screen.findByTestId('delete-spec-btn'));
  fireEvent.click(await screen.findByTestId('delete-spec-confirm'));
}

describe('deleting a spec', () => {
  it('deletes by project and spec, then returns to the list', async () => {
    const fetchFn = server(() => new Response(null, { status: 204 }));
    await confirmDelete(fetchFn);
    await waitFor(() => expect(screen.getByTestId('tfactory-portal')).toHaveAttribute('data-view', 'list'));
    // Well inside the 5 s poll: the list is fetched again at once.
    await waitFor(() => expect(screen.queryByText('s1')).toBeNull());
    const call = fetchFn.mock.calls.find(([, init]) => init?.method === 'DELETE');
    expect(String(call?.[0])).toMatch(/\/tasks\/p1:s1$/);
  });

  it('shows why a running spec is refused', async () => {
    const reason = 'Cannot delete: the task is running or queued (status: evaluating).';
    await confirmDelete(server(() => json({ detail: reason }, 409)));
    expect(await screen.findByText(new RegExp('running or queued'))).toBeInTheDocument();
    expect(screen.getByTestId('tfactory-portal')).toHaveAttribute('data-view', 'detail');
  });
});
