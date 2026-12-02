import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { App as AntApp } from 'antd';
import Tasks from '../Tasks';
import { I18nProvider } from '../../i18n';

const listMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    taskApi: { list: (...a: unknown[]) => listMock(...a) },
    executionApi: { start: vi.fn(), cancel: vi.fn(), resume: vi.fn() },
  };
});

function renderTasks() {
  return render(
    <I18nProvider>
      <AntApp>
        <Tasks />
      </AntApp>
    </I18nProvider>,
  );
}

describe('任务编排页', () => {
  beforeEach(() => {
    listMock.mockReset();
    listMock.mockResolvedValue([
      {
        id: 'task-1234567890',
        status: 'completed',
        created_at: '2026-11-01T02:00:00Z',
        subtasks: [{ id: 's1', status: 'completed', description: '生成接口' }],
      },
    ]);
  });

  it('加载任务并展示状态与子任务标签', async () => {
    renderTasks();
    expect(await screen.findByText('completed')).toBeInTheDocument();
    expect(await screen.findByText(/task-12345/)).toBeInTheDocument();
  });
});
