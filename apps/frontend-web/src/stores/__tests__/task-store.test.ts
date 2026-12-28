import { afterEach, expect, it, vi } from 'vitest';
import type { Task } from '../../shared/types';
import { toast } from '../../hooks/use-toast';
import { useProjectStore } from '../project-store';
import { startTask, useTaskStore } from '../task-store';

vi.mock('../../hooks/use-toast', () => ({ toast: vi.fn() }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const card = { id: 't1', projectId: 'p1', status: 'backlog' } as Task;
const refusal = { success: false, error: 'Not started: why' };

async function start(answer: unknown, server: unknown = { success: false }, open = 'p1') {
  useProjectStore.setState({ selectedProjectId: open });
  const updateTaskStatus = vi.fn();
  vi.stubGlobal('API', {
    updateTaskStatus,
    startTask: vi.fn().mockResolvedValue(answer),
    getTasks: vi.fn().mockResolvedValue(server),
  });
  useTaskStore.setState({ tasks: [card] });

  await startTask('t1');

  // The page never writes a status: the server records its own.
  expect(updateTaskStatus).not.toHaveBeenCalled();
  return useTaskStore.getState().tasks[0];
}

it('a refused start shows the reason and the card where the server has it', async () => {
  const shown = await start(refusal, { success: true, data: [{ ...card, status: 'human_review' }] });

  expect(shown.status).toBe('human_review');
  expect(toast).toHaveBeenCalledWith(expect.objectContaining({ description: 'Not started: why' }));
});

it('a refused start leaves the card as it was when it cannot be read back', async () => {
  expect((await start(refusal)).status).toBe('backlog');
});

it('a duplicate click leaves the card as it was', async () => {
  const shown = await start(undefined);

  expect(shown.status).toBe('backlog');
  expect(shown.executionProgress).toBeUndefined();
  expect(toast).not.toHaveBeenCalled();
});

it('a successful start shows the card in progress', async () => {
  expect((await start({ success: true })).status).toBe('in_progress');
});

it('a refused start does not load its board over another open project', async () => {
  await start(refusal, { success: true, data: [] }, 'p2');

  expect(window.API.getTasks).not.toHaveBeenCalled();
});
