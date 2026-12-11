import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Agents from '../Agents';
import { I18nProvider } from '../../i18n';

const listMock = vi.fn();
const createMock = vi.fn();
const updateMock = vi.fn();
const deleteMock = vi.fn();
const activateAllMock = vi.fn();
const runtimeMock = vi.fn();
const startRuntimeMock = vi.fn();
const stopRuntimeMock = vi.fn();
const createGlobalMock = vi.fn();
const approveMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    agentApi: {
      ...actual.agentApi,
      list: (...a: unknown[]) => listMock(...a),
      create: (...a: unknown[]) => createMock(...a),
      update: (...a: unknown[]) => updateMock(...a),
      delete: (...a: unknown[]) => deleteMock(...a),
      runtime: (...a: unknown[]) => runtimeMock(...a),
      startRuntime: (...a: unknown[]) => startRuntimeMock(...a),
      stopRuntime: (...a: unknown[]) => stopRuntimeMock(...a),
      createGlobal: (...a: unknown[]) => createGlobalMock(...a),
      approve: (...a: unknown[]) => approveMock(...a),
    },
    configApi: {
      ...actual.configApi,
      activateAll: (...a: unknown[]) => activateAllMock(...a),
    },
  };
});

function renderPage() {
  return render(
    <I18nProvider>
      <AntApp>
        <Agents />
      </AntApp>
    </I18nProvider>,
  );
}

const ago = (seconds: number) => new Date(Date.now() - seconds * 1000).toISOString();

const agents = [
  {
    id: 'a1',
    name: 'Coder',
    type: 'code_agent',
    model: 'gpt-4o',
    api_format: 'openai_chat',
    base_url: 'https://api.openai.com/v1',
    api_key_masked: 'sk-***1234',
    capabilities: [{ name: 'write_code', description: '写代码', tags: ['code', 'ts'] }],
    description: '编码智能体',
    status: 'online',
    endpoint: '',
    registered_at: '2026-11-01T00:00:00Z',
    last_heartbeat: ago(5),
  },
  {
    id: 'a2',
    name: 'Scribe',
    type: 'doc_agent',
    model: '',
    api_format: 'anthropic_messages',
    base_url: '',
    api_key_masked: '',
    capabilities: [{ name: '', description: '', tags: undefined as unknown as string[] }],
    description: '',
    status: 'offline',
    endpoint: '',
    registered_at: '2026-11-01T00:00:00Z',
    last_heartbeat: 'not-a-date',
  },
  {
    id: 'a3',
    name: 'Watcher',
    type: 'review_agent',
    model: 'claude-sonnet',
    api_format: 'custom_fmt',
    base_url: '',
    api_key_masked: 'sk-***ab',
    capabilities: [],
    description: '审阅智能体',
    status: 'busy',
    endpoint: '',
    registered_at: '2026-11-01T00:00:00Z',
    last_heartbeat: ago(200),
  },
  {
    id: 'a4',
    name: 'Idle',
    type: 'test_agent',
    model: 'gpt-4o-mini',
    api_format: 'openai_chat',
    base_url: '',
    api_key_masked: 'sk-***cd',
    capabilities: [{ name: 'odd', description: '', tags: 42 as unknown as string[] }],
    description: '',
    status: 'pending',
    endpoint: '',
    registered_at: '2026-11-01T00:00:00Z',
    last_heartbeat: ago(60),
  },
  {
    id: 'a5',
    name: 'Broken',
    type: 'x_agent',
    model: 'gpt-4o',
    api_format: 'openai_chat',
    base_url: '',
    api_key_masked: 'sk-***ef',
    capabilities: undefined,
    description: '',
    status: 'maintenance',
    endpoint: '',
    registered_at: '2026-11-01T00:00:00Z',
  },
];

const httpError = (detail: string) => ({ response: { data: { detail } } });

describe('智能体管理页', () => {
  let consoleError: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    listMock.mockReset();
    createMock.mockReset();
    updateMock.mockReset();
    deleteMock.mockReset();
    activateAllMock.mockReset();
    runtimeMock.mockReset();
    startRuntimeMock.mockReset();
    stopRuntimeMock.mockReset();
    createGlobalMock.mockReset();
    approveMock.mockReset();
    listMock.mockResolvedValue(agents);
    createMock.mockResolvedValue({ name: '我的智能体', api_key: 'sk-plain-999' });
    updateMock.mockResolvedValue({});
    deleteMock.mockResolvedValue({});
    activateAllMock.mockResolvedValue({ activated: 2 });
    // 默认：托管查询成功且未运行（非管理员看不到内置智能体，不会触发 404）
    runtimeMock.mockResolvedValue({ running: false, supported: true });
    startRuntimeMock.mockResolvedValue({
      managed: true,
      runtime: { running: true, supported: true, pid: 1234, endpoint: 'http://127.0.0.1:9101' },
    });
    stopRuntimeMock.mockResolvedValue({ stopped: true });
    createGlobalMock.mockResolvedValue({
      id: 'g1',
      name: 'GlobalCode',
      api_key: 'sk-global-1',
    });
    approveMock.mockResolvedValue({ id: 'a4', status: 'online' });
    consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  it('加载并展示智能体状态、模型与心跳标签', async () => {
    renderPage();
    expect(await screen.findByText('Coder')).toBeInTheDocument();
    expect(screen.getByText('Scribe')).toBeInTheDocument();
    expect(screen.getByText('code_agent')).toBeInTheDocument();
    expect(screen.getByText('online')).toBeInTheDocument();
    expect(screen.getByText('offline')).toBeInTheDocument();
    expect(screen.getByText('busy')).toBeInTheDocument();
    expect(screen.getByText('maintenance')).toBeInTheDocument();
    expect(screen.getByText('pending')).toBeInTheDocument();
    expect(screen.getAllByText('未上报').length).toBe(2);
    expect(screen.getByText(/已失联 \d+s/)).toBeInTheDocument();
    expect(screen.getAllByText(/\d+s 前/).length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('-').length).toBeGreaterThan(0);
  });

  it('刷新与加载失败分支', async () => {
    const user = userEvent.setup();
    listMock.mockRejectedValueOnce(new Error('boom'));
    renderPage();
    await waitFor(() => expect(consoleError).toHaveBeenCalled());
    await user.click(screen.getByRole('button', { name: /刷\s*新/ }));
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThanOrEqual(2));
    expect(await screen.findByText('Coder')).toBeInTheDocument();
  });

  it('详情弹窗展示完整信息与能力标签', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getAllByRole('button', { name: /详\s*情/ })[0]);
    expect(await screen.findByText('智能体详情')).toBeInTheDocument();
    expect(screen.getByText('https://api.openai.com/v1')).toBeInTheDocument();
    expect(screen.getByText('OpenAI Chat Completions')).toBeInTheDocument();
    expect(screen.getByText('sk-***1234')).toBeInTheDocument();
    expect(screen.getByText('write_code')).toBeInTheDocument();
    expect(screen.getByText('写代码')).toBeInTheDocument();
    expect(screen.getByText('ts')).toBeInTheDocument();
    const dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    expect(screen.queryByText('智能体详情')).toBeInTheDocument();
  });

  it('详情弹窗对缺省字段展示占位（自动推断/未知格式）', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Scribe');
    await user.click(screen.getAllByRole('button', { name: /详\s*情/ })[1]);
    expect(await screen.findByText('智能体详情')).toBeInTheDocument();
    expect(screen.getByText('自动推断')).toBeInTheDocument();
    expect(screen.getByText('Anthropic Messages')).toBeInTheDocument();
    expect(screen.getAllByText('未上报').length).toBeGreaterThan(0);

    const dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    await user.click(screen.getAllByRole('button', { name: /详\s*情/ })[2]);
    expect(await screen.findByText('custom_fmt')).toBeInTheDocument();
  });

  it('注册弹窗：校验失败提示、必填填写后创建成功并展示密钥', async () => {
    const user = userEvent.setup();
    const clipboardSpy = vi.spyOn(navigator.clipboard, 'writeText');
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getByRole('button', { name: /新增我的智能体/ }));
    await user.click(screen.getByRole('button', { name: /创\s*建/ }));
    expect(await screen.findByText('注册失败，请检查后端服务')).toBeInTheDocument();
    expect(createMock).not.toHaveBeenCalled();

    await user.type(screen.getByLabelText('智能体名称'), '我的智能体');
    await user.type(screen.getByLabelText('智能体类型'), 'custom_agent');
    await user.type(screen.getByLabelText('LLM 模型'), 'gpt-4o');
    await user.type(screen.getByLabelText('API 密钥'), 'sk-plain-999');
    await user.click(screen.getByRole('button', { name: /创\s*建/ }));
    await waitFor(() =>
      expect(createMock).toHaveBeenCalledWith({
        name: '我的智能体',
        type: 'custom_agent',
        model: 'gpt-4o',
        api_format: 'openai_chat',
        base_url: '',
        api_key: 'sk-plain-999',
        description: '',
      }),
    );
    expect(await screen.findByText('已添加智能体 我的智能体')).toBeInTheDocument();
    expect(await screen.findByText('sk-plain-999')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /复制密钥/ }));
    expect(clipboardSpy).toHaveBeenCalledWith('sk-plain-999');
    expect(await screen.findByText('已复制到剪贴板')).toBeInTheDocument();
    await user.click(screen.getAllByRole('button', { name: 'Close' }).at(-1) as HTMLElement);
  });

  it('注册成功但后端未返回密钥时不弹出密钥框', async () => {
    const user = userEvent.setup();
    createMock.mockResolvedValueOnce({ name: '无密钥' });
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getByRole('button', { name: /新增我的智能体/ }));
    await user.type(screen.getByLabelText('智能体名称'), '无密钥');
    await user.type(screen.getByLabelText('智能体类型'), 't');
    await user.type(screen.getByLabelText('LLM 模型'), 'm');
    await user.type(screen.getByLabelText('API 密钥'), 'k');
    await user.click(screen.getByRole('button', { name: /创\s*建/ }));
    expect(await screen.findByText('已添加智能体 无密钥')).toBeInTheDocument();
    expect(screen.queryByText('API 密钥 — 请立即保存')).not.toBeInTheDocument();
  });

  it('注册/编辑弹窗支持取消与密码可见切换，并覆盖能力缺省值', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getByRole('button', { name: /新增我的智能体/ }));
    let dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(dialog).getByText('👁'));
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(createMock).not.toHaveBeenCalled();

    await user.click(screen.getAllByRole('button', { name: 'edit' })[0]);
    dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(dialog).getByText('👁'));
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));

    await user.click(screen.getAllByRole('button', { name: 'edit' })[1]);
    dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    expect(within(dialog).getAllByPlaceholderText('能力名称')[0]).toHaveValue('');
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));

    await user.click(screen.getAllByRole('button', { name: 'edit' })[4]);
    dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    expect(within(dialog).queryByPlaceholderText('能力名称')).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
  });

  it('注册失败时展示后端 detail 与兜底文案', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getByRole('button', { name: /新增我的智能体/ }));
    await user.type(screen.getByLabelText('智能体名称'), 'X');
    await user.type(screen.getByLabelText('智能体类型'), 't');
    await user.type(screen.getByLabelText('LLM 模型'), 'm');
    await user.type(screen.getByLabelText('API 密钥'), 'k');

    createMock.mockRejectedValueOnce(httpError('密钥无效'));
    await user.click(screen.getByRole('button', { name: /创\s*建/ }));
    expect(await screen.findByText('密钥无效')).toBeInTheDocument();

    createMock.mockRejectedValueOnce({});
    await user.click(screen.getByRole('button', { name: /创\s*建/ }));
    expect(await screen.findByText('注册失败，请检查后端服务')).toBeInTheDocument();
  });

  it('编辑弹窗：保存时回填标签并提交成功', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getAllByRole('button', { name: 'edit' })[0]);
    expect(await screen.findByText('编辑智能体')).toBeInTheDocument();
    const nameInput = screen.getByLabelText('智能体名称') as HTMLInputElement;
    expect(nameInput.value).toBe('Coder');
    expect(
      (screen.getAllByPlaceholderText('输入标签，逗号分隔')[0] as HTMLInputElement).value,
    ).toBe('code, ts');

    await user.clear(nameInput);
    await user.type(nameInput, 'Coder2');
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    await waitFor(() => expect(updateMock).toHaveBeenCalled());
    const payload = updateMock.mock.calls[0][1] as Record<string, unknown>;
    expect(payload).toMatchObject({
      name: 'Coder2',
      type: 'code_agent',
      model: 'gpt-4o',
      api_format: 'openai_chat',
      base_url: 'https://api.openai.com/v1',
      capabilities: [{ name: 'write_code', description: '写代码', tags: ['code', 'ts'] }],
    });
    expect(payload).not.toHaveProperty('api_key');
    expect(await screen.findByText('智能体 Coder2 已更新')).toBeInTheDocument();
  });

  it('编辑弹窗：填写新密钥时一并提交', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getAllByRole('button', { name: 'edit' })[0]);
    await screen.findByText('编辑智能体');
    await user.type(screen.getByLabelText('API 密钥'), '  sk-new  ');
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    await waitFor(() => expect(updateMock).toHaveBeenCalled());
    expect((updateMock.mock.calls[0][1] as Record<string, unknown>).api_key).toBe('sk-new');
  });

  it('编辑弹窗：校验失败时提示具体字段', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getAllByRole('button', { name: 'edit' })[0]);
    await screen.findByText('编辑智能体');
    await user.clear(screen.getByLabelText('智能体名称'));
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText(/请检查表单必填项/)).toBeInTheDocument();
    expect(updateMock).not.toHaveBeenCalled();
  });

  it('编辑弹窗：新增/删除能力并提交', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getAllByRole('button', { name: 'edit' })[0]);
    await screen.findByText('编辑智能体');

    await user.click(screen.getByRole('button', { name: /添加能力/ }));
    const names = screen.getAllByPlaceholderText('能力名称');
    const descriptions = screen.getAllByPlaceholderText('能力描述');
    const tags = screen.getAllByPlaceholderText('输入标签，逗号分隔');
    await user.type(names[1], 'review');
    await user.type(descriptions[1], '审查');
    fireEvent.change(tags[1], { target: { value: 'a, b' } });

    await user.click(screen.getAllByRole('button', { name: /删\s*除/ })[0]);
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    await waitFor(() => expect(updateMock).toHaveBeenCalled());
    expect((updateMock.mock.calls[0][1] as Record<string, unknown>).capabilities).toEqual([
      { name: 'review', description: '审查', tags: ['a', 'b'] },
    ]);
  });

  it('编辑失败时展示 detail 与兜底文案', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getAllByRole('button', { name: 'edit' })[0]);
    await screen.findByText('编辑智能体');
    updateMock.mockRejectedValueOnce(httpError('模型不可用'));
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('模型不可用')).toBeInTheDocument();

    updateMock.mockRejectedValueOnce({});
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('编辑失败，请检查后端服务')).toBeInTheDocument();
  });

  it('编辑弹窗：非字符串/数组的能力标签回退为空数组', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getAllByRole('button', { name: 'edit' })[3]);
    await screen.findByText('编辑智能体');
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    await waitFor(() => expect(updateMock).toHaveBeenCalled());
    expect((updateMock.mock.calls[0][1] as Record<string, unknown>).capabilities).toEqual([
      { name: 'odd', description: '', tags: [] },
    ]);
  });

  it('编辑弹窗取消按钮关闭弹窗', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getAllByRole('button', { name: 'edit' })[0]);
    await screen.findByText('编辑智能体');
    const dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(updateMock).not.toHaveBeenCalled();
  });

  it('审批待上线：成功与失败分支', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getByRole('button', { name: /审批待上线/ }));
    expect(await screen.findByText('已审批 2 个待上线智能体')).toBeInTheDocument();

    activateAllMock.mockRejectedValueOnce(httpError('无权限'));
    await user.click(screen.getByRole('button', { name: /审批待上线/ }));
    expect(await screen.findByText('无权限')).toBeInTheDocument();

    activateAllMock.mockRejectedValueOnce({});
    await user.click(screen.getByRole('button', { name: /审批待上线/ }));
    expect(await screen.findByText('激活失败')).toBeInTheDocument();

    activateAllMock.mockResolvedValueOnce({});
    await user.click(screen.getByRole('button', { name: /审批待上线/ }));
    expect(await screen.findByText('已审批 0 个待上线智能体')).toBeInTheDocument();
  });

  it('管理员注册全局智能体并展示一次性密钥', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getByRole('button', { name: /注册全局智能体/ }));
    const dialog = screen.getAllByRole('dialog').at(-1) as HTMLElement;
    await user.type(within(dialog).getByLabelText('智能体名称'), 'GlobalCode');
    await user.type(within(dialog).getByLabelText('智能体类型'), 'code_agent');
    await user.type(within(dialog).getByLabelText('LLM 模型'), 'gpt-4o');
    await user.type(within(dialog).getByLabelText('API 密钥'), 'sk-global-1');
    await user.click(within(dialog).getByRole('button', { name: /注\s*册/ }));

    await waitFor(() =>
      expect(createGlobalMock).toHaveBeenCalledWith({
        name: 'GlobalCode',
        type: 'code_agent',
        model: 'gpt-4o',
        api_format: 'openai_chat',
        base_url: '',
        api_key: 'sk-global-1',
        description: '',
        endpoint: '',
      }),
    );
    expect(await screen.findByText('已注册全局智能体 GlobalCode')).toBeInTheDocument();
    expect(await screen.findByText('sk-global-1')).toBeInTheDocument();
  });

  it('单条审批待上线智能体：成功与失败分支', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    const row = screen.getByText('Idle').closest('tr') as HTMLElement;
    await user.click(within(row).getByRole('button', { name: /审\s*批/ }));
    await waitFor(() => expect(approveMock).toHaveBeenCalledWith('a4'));
    expect(await screen.findByText('已审批 Idle')).toBeInTheDocument();

    approveMock.mockRejectedValueOnce(httpError('尚未上报端点'));
    const row2 = screen.getByText('Idle').closest('tr') as HTMLElement;
    await user.click(within(row2).getByRole('button', { name: /审\s*批/ }));
    expect(await screen.findByText('尚未上报端点')).toBeInTheDocument();
  });

  it('删除智能体：确认后成功与失败分支', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await user.click(screen.getAllByRole('button', { name: 'delete' })[0]);
    expect(await screen.findByText('确定删除 Coder 吗？')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /确\s*认/ }));
    await waitFor(() => expect(deleteMock).toHaveBeenCalledWith('a1'));
    expect(await screen.findByText('已删除 Coder')).toBeInTheDocument();

    deleteMock.mockRejectedValueOnce(httpError('被引用'));
    await user.click(screen.getAllByRole('button', { name: 'delete' })[0]);
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('被引用')).toBeInTheDocument();

    deleteMock.mockRejectedValueOnce({});
    await user.click(screen.getAllByRole('button', { name: 'delete' })[0]);
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('删除失败')).toBeInTheDocument();
  });

  it('普通用户看不到审批、编辑与删除入口', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'bob', role: 'user' }));
    renderPage();
    await screen.findByText('Coder');
    expect(screen.queryByRole('button', { name: /审批待上线/ })).not.toBeInTheDocument();
    expect(screen.queryAllByRole('button', { name: 'edit' })).toHaveLength(0);
    expect(screen.queryAllByRole('button', { name: 'delete' })).toHaveLength(0);
    expect(screen.getByRole('button', { name: /新增我的智能体/ })).toBeInTheDocument();
  });

  it('回填托管运行态：未运行显示启动按钮，运行中显示停止按钮', async () => {
    runtimeMock.mockImplementation((id: string) =>
      Promise.resolve({ running: id === 'a1', supported: true }),
    );
    renderPage();
    await screen.findByText('Coder');

    // GET /agents/{id}/runtime 为每一行回填状态
    await waitFor(() => expect(runtimeMock).toHaveBeenCalledTimes(agents.length));
    expect(await screen.findByText('运行中')).toBeInTheDocument();
    expect(screen.getAllByText('未运行')).toHaveLength(agents.length - 1);
    expect(screen.getByRole('button', { name: /停止服务/ })).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: /启动服务/ })).toHaveLength(agents.length - 1);
  });

  it('点击启动服务调用托管接口并提示成功', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await waitFor(() => expect(runtimeMock).toHaveBeenCalledTimes(agents.length));

    await user.click(screen.getAllByRole('button', { name: /启动服务/ })[0]);
    await waitFor(() => expect(startRuntimeMock).toHaveBeenCalledWith('a1'));
    expect(await screen.findByText('已启动 Coder 的托管服务')).toBeInTheDocument();
    // 启动后端会回填 endpoint，页面需要重新拉一次列表
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThanOrEqual(2));
  });

  it('点击停止服务调用托管接口并区分是否真的停掉', async () => {
    const user = userEvent.setup();
    runtimeMock.mockResolvedValue({ running: true, supported: true });
    renderPage();
    await screen.findByText('Coder');
    await waitFor(() => expect(runtimeMock).toHaveBeenCalledTimes(agents.length));

    await user.click(screen.getAllByRole('button', { name: /停止服务/ })[0]);
    await waitFor(() => expect(stopRuntimeMock).toHaveBeenCalledWith('a1'));
    expect(await screen.findByText('已停止 Coder 的托管服务')).toBeInTheDocument();

    stopRuntimeMock.mockResolvedValueOnce({ stopped: false });
    await user.click(screen.getAllByRole('button', { name: /停止服务/ })[0]);
    expect(await screen.findByText('Coder 的托管服务当前未运行')).toBeInTheDocument();
  });

  it('启动失败时展示后端 detail 与兜底文案', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('Coder');
    await waitFor(() => expect(runtimeMock).toHaveBeenCalledTimes(agents.length));

    startRuntimeMock.mockRejectedValueOnce(httpError('已运行 2 个托管智能体'));
    await user.click(screen.getAllByRole('button', { name: /启动服务/ })[0]);
    expect(await screen.findByText('已运行 2 个托管智能体')).toBeInTheDocument();

    startRuntimeMock.mockRejectedValueOnce({});
    await user.click(screen.getAllByRole('button', { name: /启动服务/ })[0]);
    expect(await screen.findByText('启动托管服务失败')).toBeInTheDocument();
  });

  it('停止失败时展示后端 detail 与兜底文案', async () => {
    const user = userEvent.setup();
    runtimeMock.mockResolvedValue({ running: true, supported: true });
    renderPage();
    await screen.findByText('Coder');
    await waitFor(() => expect(runtimeMock).toHaveBeenCalledTimes(agents.length));

    stopRuntimeMock.mockRejectedValueOnce(httpError('进程仍在退出'));
    await user.click(screen.getAllByRole('button', { name: /停止服务/ })[0]);
    expect(await screen.findByText('进程仍在退出')).toBeInTheDocument();

    stopRuntimeMock.mockRejectedValueOnce({});
    await user.click(screen.getAllByRole('button', { name: /停止服务/ })[0]);
    expect(await screen.findByText('停止托管服务失败')).toBeInTheDocument();
  });

  it('托管不支持与查询失败的行分别展示不支持与占位', async () => {
    runtimeMock.mockImplementation((id: string) => {
      if (id === 'a1')
        return Promise.resolve({ running: false, supported: false, reason: '仅 Linux' });
      if (id === 'a2') return Promise.reject(httpError('Agent not found'));
      return Promise.resolve({ running: false, supported: true });
    });
    renderPage();
    await screen.findByText('Coder');
    await waitFor(() => expect(runtimeMock).toHaveBeenCalledTimes(agents.length));

    expect(await screen.findByText('不支持')).toBeInTheDocument();
    // 查询失败（404）不应弹错，只显示占位符
    expect(screen.getAllByText('—').length).toBeGreaterThanOrEqual(1);
  });
});
