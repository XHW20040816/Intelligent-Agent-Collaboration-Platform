import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { App as AntApp } from 'antd';
import Dashboard from '../Dashboard';
import { I18nProvider } from '../../i18n';

const agentList = vi.fn();
const intentList = vi.fn();
const taskList = vi.fn();
const projectList = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    agentApi: { list: (...a: unknown[]) => agentList(...a) },
    intentApi: { list: (...a: unknown[]) => intentList(...a) },
    taskApi: { list: (...a: unknown[]) => taskList(...a) },
    projectApi: { ...actual.projectApi, list: (...a: unknown[]) => projectList(...a) },
  };
});

function renderDashboard() {
  return render(
    <I18nProvider>
      <AntApp>
        <Dashboard />
      </AntApp>
    </I18nProvider>,
  );
}

describe('仪表盘', () => {
  beforeEach(() => {
    agentList.mockReset();
    intentList.mockReset();
    taskList.mockReset();
    projectList.mockReset();
    agentList.mockResolvedValue([{ id: 'a1', name: 'Coder', status: 'ONLINE' }]);
    intentList.mockResolvedValue([{ id: 'i1', status: 'completed' }]);
    taskList.mockResolvedValue([{ id: 't1', status: 'completed' }]);
    projectList.mockResolvedValue([{ id: 'p1', name: 'Demo', file_count: 2 }]);
  });

  it('渲染首页标题与四类统计', async () => {
    renderDashboard();
    expect(await screen.findByText(/IACP/i)).toBeInTheDocument();
    expect(await screen.findByText('Coder')).toBeInTheDocument();
    expect(await screen.findByText('Demo')).toBeInTheDocument();
  });
});
