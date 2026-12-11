import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import MessagesPage from '../Messages';
import { I18nProvider } from '../../i18n';

const listMock = vi.fn();
const groupsMock = vi.fn();
const groupMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    messageApi: {
      list: (...a: unknown[]) => listMock(...a),
      groups: (...a: unknown[]) => groupsMock(...a),
      group: (...a: unknown[]) => groupMock(...a),
    },
  };
});

function renderPage() {
  return render(
    <I18nProvider>
      <AntApp>
        <MessagesPage />
      </AntApp>
    </I18nProvider>,
  );
}

const longCode = 'const answer = 42;\n'.repeat(4);

const messages = [
  {
    id: 'm1',
    msg_id: 'msg-1',
    session_id: 'sess-1234567890abcdef',
    sender_id: 'orchestrator-alpha',
    receiver_id: 'llm:gpt-4',
    performative: 'REQUEST',
    content: { description: '描述文本' },
    in_reply_to: null,
    timestamp: '2026-11-01T02:00:00Z',
  },
  {
    id: 'm2',
    msg_id: 'msg-2',
    session_id: 'sess-2',
    sender_id: 'agent-1234567890123',
    receiver_id: 'orchestrator',
    performative: 'INFORM',
    content: { code: longCode },
    in_reply_to: 'msg-1',
    timestamp: '2026-11-01T03:00:00Z',
  },
  {
    id: 'm3',
    msg_id: 'msg-3',
    session_id: 'sess-3',
    sender_id: 'sender-b',
    receiver_id: 'receiver-c',
    performative: 'UNKNOWN',
    content: null,
    in_reply_to: null,
    timestamp: '2026-11-01T04:00:00Z',
  },
  {
    id: 'm4',
    msg_id: 'msg-4',
    session_id: 'sess-4',
    sender_id: 'sender-d',
    receiver_id: 'receiver-d',
    performative: 'CHAT',
    content: { unknown: 'y'.repeat(200) },
    in_reply_to: null,
    timestamp: '2026-11-01T05:00:00Z',
  },
  {
    id: 'm5',
    msg_id: 'msg-5',
    session_id: 'sess-5',
    sender_id: 'llm:claude',
    receiver_id: 'receiver-e',
    performative: 'COMMIT',
    content: { unknown: '短内容' },
    in_reply_to: null,
    timestamp: '2026-11-01T06:00:00Z',
  },
];

describe('消息日志页', () => {
  beforeEach(() => {
    listMock.mockReset();
    groupsMock.mockReset();
    groupMock.mockReset();
    listMock.mockResolvedValue(messages);
    groupsMock.mockResolvedValue([]);
    groupMock.mockResolvedValue(null);
  });

  it('加载消息并展示通信路径与内容预览', async () => {
    renderPage();
    expect(await screen.findByText('描述文本')).toBeInTheDocument();
    expect(screen.getByText('共 5 条消息')).toBeInTheDocument();
    expect(screen.getAllByText('编排器').length).toBe(2);
    expect(screen.getByText('llm:gpt-4')).toBeInTheDocument();
    expect(screen.getByText('agent-12345678')).toBeInTheDocument();
    expect(screen.getByText('sender-b')).toBeInTheDocument();
    expect(screen.getByText('llm:claude')).toBeInTheDocument();
    expect(screen.getByText('UNKNOWN')).toBeInTheDocument();
    expect(listMock).toHaveBeenCalled();
  });

  it('加载失败时清空列表', async () => {
    listMock.mockRejectedValueOnce(new Error('boom'));
    renderPage();
    expect(await screen.findByText('共 0 条消息')).toBeInTheDocument();
  });

  it('刷新按钮与过滤按钮（空/非空）分别调用接口', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('共 5 条消息');
    const initialCalls = listMock.mock.calls.length;

    await user.click(screen.getByRole('button', { name: /刷\s*新/ }));
    await waitFor(() => expect(listMock.mock.calls.length).toBe(initialCalls + 1));
    expect(listMock.mock.calls[initialCalls][0]).toBeUndefined();

    const input = screen.getByPlaceholderText('按 Session ID 过滤...');
    await user.type(input, 'sess-xyz{enter}');
    await waitFor(() => expect(listMock).toHaveBeenLastCalledWith('sess-xyz', 1, 200));

    await user.clear(input);
    await user.click(screen.getByRole('button', { name: /过\s*滤/ }));
    await waitFor(() => expect(listMock).toHaveBeenLastCalledWith(undefined, 1, 200));
  });

  it('点击行展开详情，可复制内容并按会话过滤', async () => {
    const user = userEvent.setup();
    const clipboardSpy = vi.spyOn(navigator.clipboard, 'writeText');
    renderPage();
    await screen.findByText('共 5 条消息');
    await user.click(screen.getByText('REQUEST'));
    expect(await screen.findByText('复制内容')).toBeInTheDocument();
    expect(screen.getByText('Session:')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /复制内容/ }));
    expect(clipboardSpy).toHaveBeenCalledWith(JSON.stringify({ description: '描述文本' }, null, 2));
    expect(await screen.findByText('已复制')).toBeInTheDocument();

    await user.click(screen.getByText('sess-1234567890a...'));
    const input = screen.getByPlaceholderText('按 Session ID 过滤...') as HTMLInputElement;
    expect(input.value).toBe('sess-1234567890abcdef');
    await waitFor(() => expect(listMock).toHaveBeenLastCalledWith('sess-1234567890abcdef', 1, 200));
  });

  it('再次点击同一行收起展开内容', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('共 5 条消息');
    await user.click(screen.getByText('REQUEST'));
    expect(await screen.findByText('复制内容')).toBeInTheDocument();
    await user.click(screen.getByText('REQUEST'));
    await waitFor(() => expect(screen.getByText('复制内容')).not.toBeVisible());
  });

  it('长代码内容使用代码卡片展示', async () => {
    const user = userEvent.setup();
    const { container } = renderPage();
    await screen.findByText('共 5 条消息');
    await user.click(screen.getByText('INFORM'));
    await waitFor(() => expect(container.querySelector('.code-card')).not.toBeNull());
    expect(container.querySelector('.code-card')?.textContent).toContain('const answer = 42;');
  });

  it('空内容消息展开后显示占位文案', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('共 5 条消息');
    await user.click(screen.getByText('UNKNOWN'));
    expect(await screen.findByText('无内容')).toBeInTheDocument();
  });

  it('超长 JSON 内容预览截断并追加省略号', async () => {
    renderPage();
    await screen.findByText('共 5 条消息');
    const preview = screen
      .getAllByText(/^\{.*\.\.\.$/)
      .find((el) => el.textContent?.includes('unknown'));
    expect(preview).toBeTruthy();
  });

  it('支持按时间排序、按类型过滤与清空过滤框', async () => {
    const user = userEvent.setup();
    const { container } = renderPage();
    await screen.findByText('共 5 条消息');

    await user.click(screen.getAllByText('时间')[0]);

    const trigger = container.querySelector('.ant-table-filter-trigger') as HTMLElement;
    await user.click(trigger);
    const dropdown = document.querySelector('.ant-table-filter-dropdown') as HTMLElement;
    await user.click(within(dropdown).getByText('REQUEST'));
    await user.click(within(dropdown).getByRole('button', { name: 'OK' }));

    const input = screen.getByPlaceholderText('按 Session ID 过滤...') as HTMLInputElement;
    await user.type(input, 'abc');
    const clear = container.querySelector('.ant-input-clear-icon') as HTMLElement;
    await user.click(clear);
    expect(input.value).toBe('');
    await waitFor(() => expect(listMock).toHaveBeenCalled());
  });

  it('切换到群聊视图并返回列表', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('共 5 条消息');
    await user.click(screen.getByText('群聊'));
    expect(await screen.findByText('暂无群聊')).toBeInTheDocument();
    await user.click(screen.getByText('列表'));
    expect(await screen.findByText('共 5 条消息')).toBeInTheDocument();
  });
});
