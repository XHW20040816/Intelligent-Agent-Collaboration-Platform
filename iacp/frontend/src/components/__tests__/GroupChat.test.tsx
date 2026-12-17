import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import GroupChat from '../GroupChat';
import type { AgentGroup, AgentGroupDetail, GroupMessage } from '../../types';

const groupsMock = vi.fn();
const groupMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    messageApi: {
      ...actual.messageApi,
      groups: (...args: unknown[]) => groupsMock(...args),
      group: (...args: unknown[]) => groupMock(...args),
    },
  };
});

const members: AgentGroup['members'] = [
  {
    agent_id: 'a1',
    agent_name: '阿波罗',
    agent_type: 'react',
    role: 'worker',
    status: 'joined',
    speaks: 3,
  },
  {
    agent_id: 'a2',
    agent_name: '雅典娜',
    agent_type: 'planner',
    role: 'leader',
    status: 'mystery',
    speaks: 0,
  },
];

function makeGroup(over: Partial<AgentGroup> = {}): AgentGroup {
  return {
    id: 'g1',
    task_id: 'task-abcdef123456',
    protocol: null,
    status: 'formed',
    round: 3,
    max_rounds: 5,
    llm_calls: 4,
    fallback_levels: 0,
    levels: [],
    created_at: null,
    closed_at: null,
    members,
    help: [],
    ...over,
  };
}

function makeDetail(over: Partial<AgentGroupDetail> = {}): AgentGroupDetail {
  return { ...makeGroup(), messages: [], ...over };
}

function message(
  id: string,
  content: Record<string, unknown>,
  over: Partial<GroupMessage> = {},
): GroupMessage {
  return {
    id,
    msg_id: `msg-${id}`,
    sender_id: 'a1',
    sender_name: '阿波罗',
    sender_type: 'agent',
    performative: 'CHAT',
    content,
    round: 1,
    timestamp: '2026-12-10T08:00:00Z',
    ...over,
  };
}

function renderChat() {
  return render(<GroupChat />);
}

describe('GroupChat', () => {
  beforeEach(() => {
    groupsMock.mockReset();
    groupMock.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('群列表为空时展示空状态与提示', async () => {
    groupsMock.mockResolvedValue([]);
    renderChat();

    expect(await screen.findByText('暂无群聊')).toBeInTheDocument();
    expect(screen.getByText('选择左侧群聊查看协商过程')).toBeInTheDocument();
  });

  it('群列表加载失败时退化为空列表', async () => {
    groupsMock.mockRejectedValue(new Error('network down'));
    renderChat();

    expect(await screen.findByText('暂无群聊')).toBeInTheDocument();
  });

  it('渲染群列表（含回退层数），自动选中首个群并可切换选中', async () => {
    groupsMock.mockResolvedValue([
      makeGroup({ id: 'g1', status: 'negotiating', fallback_levels: 2 }),
      makeGroup({ id: 'g2', status: 'mystery', task_id: 'task-zzzz999999' }),
    ]);
    groupMock.mockImplementation((id: string) =>
      Promise.resolve(makeDetail({ id, status: 'formed', messages: [] })),
    );

    renderChat();

    await waitFor(() => expect(groupMock).toHaveBeenCalledWith('g1'));
    expect(await screen.findByText('群聊记录为空')).toBeInTheDocument();
    expect(screen.getByText('协商中')).toBeInTheDocument();
    expect(screen.getByText('mystery')).toBeInTheDocument();
    expect(screen.getByText(/2 层回退/)).toBeInTheDocument();
    expect(screen.queryByText(/0 层回退/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByText('任务 task-zzz'));
    await waitFor(() => expect(groupMock).toHaveBeenCalledWith('g2'));
  });

  it('详情加载失败时保持占位空状态', async () => {
    groupsMock.mockResolvedValue([makeGroup()]);
    groupMock.mockRejectedValue(new Error('detail down'));

    renderChat();

    await waitFor(() => expect(groupMock).toHaveBeenCalledWith('g1'));
    expect(screen.getByText('选择左侧群聊查看协商过程')).toBeInTheDocument();
  });

  it('详情为空消息时展示空记录，并渲染成员状态（含未知状态）', async () => {
    groupsMock.mockResolvedValue([makeGroup()]);
    groupMock.mockResolvedValue(makeDetail({ messages: [] }));

    renderChat();

    expect(await screen.findByText('群聊记录为空')).toBeInTheDocument();
    expect(screen.getByText(/已入群 · 发言 3 次/)).toBeInTheDocument();
    expect(screen.getByText(/mystery · 发言 0 次/)).toBeInTheDocument();
  });

  it('渲染各类群消息卡片：议题、分工、求助、旁注、发言与原始内容', async () => {
    const messages: GroupMessage[] = [
      message('m1', { kind: 'topic' }, { performative: 'GROUP_CREATE' }),
      message(
        'm2',
        {
          kind: 'topic',
          level: 2,
          nodes: [
            { node_id: 'n1', description: '节点一', requested_type: 'llm' },
            { node_id: 'n2', description: '节点二' },
          ],
        },
        { performative: 'PROPOSE' },
      ),
      message('m3', {
        kind: 'commit',
        assignments: {
          n1: { agent_name: '阿波罗', contested: true },
          n2: { agent_name: '雅典娜' },
        },
      }),
      message('m4', { kind: 'commit' }),
      message('m5', {
        kind: 'help',
        node: { node_id: 'n3', description: '失败节点' },
        failed_agent: '阿波罗',
        reason: '超时',
      }),
      message('m6', { kind: 'help' }),
      message('m7', { kind: 'note', text: '旁注一条' }),
      message('m8', { kind: 'note' }),
      message(
        'm9',
        {
          kind: 'speak',
          claims: [
            { node_id: 'n1', confidence: 0.82, reason: '擅长' },
            { node_id: 'n2', confidence: 0 },
          ],
          yields: ['n2'],
        },
        { sender_type: 'orchestrator', sender_name: '', performative: 'WEIRD' },
      ),
      message(
        'm10',
        { kind: 'speak', text: '我来认领', claims: [], yields: [] },
        { sender_name: '雅典娜', performative: 'JOIN', sender_type: '' },
      ),
      message('m11', { kind: 'speak', text: '补充说明' }),
      message('m12', { kind: 'raw', foo: 'bar' }),
    ];
    groupsMock.mockResolvedValue([makeGroup()]);
    groupMock.mockResolvedValue(makeDetail({ messages }));

    const { container } = renderChat();

    expect(await screen.findByText('旁注一条')).toBeInTheDocument();
    expect(screen.getAllByTestId('group-topic')).toHaveLength(2);
    expect(screen.getByText('建群')).toBeInTheDocument();
    expect(screen.getByText('新议题')).toBeInTheDocument();
    expect(screen.getByText('第 3 层 · 待认领节点')).toBeInTheDocument();
    expect(screen.getByText('（建议类型 llm）')).toBeInTheDocument();

    expect(screen.getAllByTestId('group-commit')).toHaveLength(2);
    expect(screen.getAllByText('第 1 层')).toHaveLength(2);
    expect(screen.getByText('多人认领')).toBeInTheDocument();

    expect(screen.getAllByTestId('group-help')).toHaveLength(2);
    expect(screen.getByText(/节点 n3 执行失败，寻找接手人/)).toBeInTheDocument();
    expect(screen.getByText('失败原因：超时')).toBeInTheDocument();

    expect(screen.getAllByTestId('group-speak')).toHaveLength(3);
    expect(screen.getByText('认领 n1 · 信心 82% · 擅长')).toBeInTheDocument();
    expect(screen.getByText('认领 n2 · 信心 0%')).toBeInTheDocument();
    expect(screen.getByText('让出 n2')).toBeInTheDocument();
    expect(screen.getByText('（无文字说明）')).toBeInTheDocument();
    expect(screen.getByText('我来认领')).toBeInTheDocument();
    expect(screen.getByText('补充说明')).toBeInTheDocument();
    expect(screen.getByText('?')).toBeInTheDocument();

    expect(container.querySelector('pre')?.textContent).toContain('"foo": "bar"');
  });

  it('群公约为空时提示尚未协商，且省略 help 时按空数组处理', async () => {
    const bare = makeDetail({ messages: [message('m1', { kind: 'note', text: '空公约' })] });
    delete (bare as { help?: unknown }).help;
    groupsMock.mockResolvedValue([makeGroup()]);
    groupMock.mockResolvedValue(bare);

    renderChat();

    expect(await screen.findByText('尚未完成任何一层的协商')).toBeInTheDocument();
    expect(screen.queryByTestId('group-help-record')).not.toBeInTheDocument();
  });

  it('群公约展示各层分工、共识、回退授标与求助记录', async () => {
    const messages = [message('m1', { kind: 'note', text: '有公约' })];
    const charter = makeDetail({
      messages,
      levels: [
        {
          level: 0,
          status: 'formed',
          consensus: 'full',
          assignments: {
            n1: { agent_id: 'a1', source: 'consensus' },
            n2: { agent_id: 'a9', source: 'fallback' },
            n3: { agent_id: null, source: 'other' },
          },
        },
        {
          level: 1,
          status: 'mystery',
          consensus: 'mystery',
          assignments: {},
          reason: '人工介入',
          rounds: 2,
          llm_calls: 4,
        },
        {
          level: 2,
          status: 'fallback',
          consensus: '',
          assignments: undefined as unknown as Record<
            string,
            { agent_id: string | null; source: string }
          >,
        },
      ],
      help: [
        {
          round: 1,
          node_id: 'n3',
          failed_agent: 'a1',
          asked: ['a1', 'a2'],
          willing: ['a2'],
          helper: 'a2',
        },
        {
          round: 2,
          node_id: 'n4',
          failed_agent: '',
          asked: [],
          willing: [],
          helper: null,
        },
        {
          round: 3,
          node_id: 'n5',
          failed_agent: 'ghost',
          asked: [],
          willing: [],
          helper: null,
        },
      ],
    });
    groupsMock.mockResolvedValue([makeGroup()]);
    groupMock.mockResolvedValue(charter);

    renderChat();

    expect(await screen.findByTestId('group-charter')).toBeInTheDocument();
    expect(screen.getByText('协商定团')).toBeInTheDocument();
    expect(screen.getByText('含回退')).toBeInTheDocument();
    expect(screen.getByText('mystery')).toBeInTheDocument();
    expect(screen.getByText(/全员确认 · 0 轮 · 0 次模型调用/)).toBeInTheDocument();
    expect(screen.getByText(/mystery · 2 轮 · 4 次模型调用/)).toBeInTheDocument();
    expect(screen.getAllByText('回退授标')).toHaveLength(1);
    expect(screen.getByTestId('group-charter')).toHaveTextContent('n3 未绑定');
    expect(screen.getByTestId('group-charter')).toHaveTextContent('n2 a9');
    expect(screen.getByText('原因：人工介入')).toBeInTheDocument();

    const records = screen.getAllByTestId('group-help-record');
    expect(records).toHaveLength(3);
    expect(records[0]).toHaveTextContent('询问 2 人');
    expect(records[0]).toHaveTextContent('雅典娜 接手');
    expect(records[1]).toHaveTextContent('无人接手，转自愈链路');
    expect(records[2]).toHaveTextContent('ghost');
    expect(records[2]).toHaveTextContent('无人接手，转自愈链路');
  });

  it('点击刷新图标重新拉取群列表', async () => {
    groupsMock.mockResolvedValue([makeGroup()]);
    groupMock.mockResolvedValue(makeDetail({ messages: [] }));

    const { container } = renderChat();
    await screen.findByText('群聊记录为空');
    expect(groupsMock).toHaveBeenCalledTimes(1);

    const reload = container.querySelector('.anticon-reload');
    expect(reload).not.toBeNull();
    fireEvent.click(reload as Element);

    await waitFor(() => expect(groupsMock).toHaveBeenCalledTimes(2));
  });

  it('协商中按 4 秒轮询刷新详情与列表，卸载后清除定时器', async () => {
    const intervals: Array<() => void> = [];
    const setIntervalSpy = vi.spyOn(window, 'setInterval').mockImplementation(((
      cb: () => void,
      delay?: number,
    ) => {
      if (delay === 4000) intervals.push(cb);
      return 99;
    }) as unknown as typeof setInterval);
    const clearIntervalSpy = vi.spyOn(window, 'clearInterval');
    groupsMock.mockResolvedValue([makeGroup({ status: 'negotiating' })]);
    groupMock.mockResolvedValue(
      makeDetail({
        status: 'negotiating',
        messages: [message('m1', { kind: 'note', text: '轮询中' })],
      }),
    );

    const { unmount } = renderChat();

    expect(await screen.findByText('轮询中')).toBeInTheDocument();
    await waitFor(() => expect(intervals).toHaveLength(1));

    await act(async () => {
      intervals[0]();
      await Promise.resolve();
    });

    await waitFor(() => expect(groupMock).toHaveBeenCalledTimes(2));
    expect(groupsMock).toHaveBeenCalledTimes(2);

    unmount();
    expect(clearIntervalSpy).toHaveBeenCalledWith(99);
    expect(setIntervalSpy).toHaveBeenCalled();
  });

  it('建群中同样开启轮询', async () => {
    const intervals: Array<() => void> = [];
    vi.spyOn(window, 'setInterval').mockImplementation(((cb: () => void, delay?: number) => {
      if (delay === 4000) intervals.push(cb);
      return 7;
    }) as unknown as typeof setInterval);
    groupsMock.mockResolvedValue([makeGroup({ status: 'forming' })]);
    groupMock.mockResolvedValue(
      makeDetail({
        status: 'forming',
        messages: [message('m1', { kind: 'note', text: '建群轮询' })],
      }),
    );

    renderChat();

    expect(await screen.findByText('建群轮询')).toBeInTheDocument();
    await waitFor(() => expect(intervals).toHaveLength(1));
  });
});
