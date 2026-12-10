import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Intents from '../Intents';
import { I18nProvider } from '../../i18n';
import type { Intent } from '../../types';

const submitMock = vi.fn();
const projectListMock = vi.fn();
const triggersMock = vi.fn();
const createTaskMock = vi.fn();
const startTaskMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    intentApi: {
      ...actual.intentApi,
      submit: (...args: unknown[]) => submitMock(...args),
    },
    taskApi: {
      ...actual.taskApi,
      create: (...args: unknown[]) => createTaskMock(...args),
      start: (...args: unknown[]) => startTaskMock(...args),
    },
    projectApi: {
      ...actual.projectApi,
      list: (...args: unknown[]) => projectListMock(...args),
    },
    skillApi: {
      ...actual.skillApi,
      triggers: (...args: unknown[]) => triggersMock(...args),
    },
  };
});

function renderIntents() {
  return render(
    <I18nProvider>
      <AntApp>
        <Intents />
      </AntApp>
    </I18nProvider>,
  );
}

function makeIntent(overrides: Partial<Intent> = {}): Intent {
  return {
    id: 'intent-1',
    user_input: '写一个登录接口',
    status: 'parsed',
    created_at: '2026-11-01T02:00:00Z',
    parsed: {
      intent_type: 'code_generation',
      target_description: 'FastAPI 登录接口',
      requirements: ['POST /login 登录'],
      constraints: { language: 'python', framework: 'fastapi' },
      subtasks: [
        {
          node_id: '1',
          agent_type: 'code_agent',
          description: '实现登录接口',
          dependencies: [],
        },
        {
          node_id: '2',
          agent_type: 'test_agent',
          description: '补充单元测试',
          dependencies: ['1', '2'],
        },
      ],
      confidence: 0.93,
    },
    ...overrides,
  };
}

async function typeAndSubmit(text: string) {
  const user = userEvent.setup();
  const box = screen.getByRole('textbox');
  await user.clear(box);
  await user.type(box, text);
  await user.click(screen.getByRole('button', { name: /提交意图/ }));
  return user;
}

describe('意图提交页', () => {
  beforeEach(() => {
    submitMock.mockReset();
    projectListMock.mockReset();
    triggersMock.mockReset();
    createTaskMock.mockReset();
    startTaskMock.mockReset();
    projectListMock.mockResolvedValue([]);
    triggersMock.mockResolvedValue([]);
    createTaskMock.mockResolvedValue({ id: 'task-1234567890abc' });
    startTaskMock.mockResolvedValue({ status: 'started' });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('空输入与缺少新项目名称时给出校验提示', async () => {
    const user = userEvent.setup();
    renderIntents();
    const box = screen.getByRole('textbox');
    fireEvent.keyDown(box, { key: 'Enter', code: 'Enter', ctrlKey: true });
    expect(await screen.findByText('请输入开发意图')).toBeInTheDocument();

    await user.type(box, '写一个接口');
    await user.click(screen.getByLabelText('创建新项目'));
    await user.click(screen.getByRole('button', { name: /提交意图/ }));
    expect(await screen.findByText('请输入新项目名称')).toBeInTheDocument();
    expect(submitMock).not.toHaveBeenCalled();

    // Ctrl / Meta + Enter 都可提交
    submitMock.mockResolvedValue(makeIntent());
    await user.click(screen.getByLabelText('创建新项目'));
    fireEvent.keyDown(box, { key: 'Enter', code: 'Enter', metaKey: true });
    expect(await screen.findByText('意图解析结果')).toBeInTheDocument();
    expect(submitMock).toHaveBeenCalledTimes(1);
  });

  it('后端返回简短的解析失败原因时原文展示', async () => {
    submitMock.mockResolvedValue({
      status: 'failed',
      parsed: { error: '模型不可用' },
    });
    renderIntents();
    await typeAndSubmit('写一个登录接口');
    expect((await screen.findAllByText('意图解析失败：模型不可用')).length).toBeGreaterThan(0);
  });

  it('成功提交后展示完整解析结果，并创建任务、切换档位与重新启动', async () => {
    submitMock.mockResolvedValue(
      makeIntent({
        skill_triggers: ['@ui-ux'],
        semantic_context: undefined,
        parsed: {
          ...makeIntent().parsed!,
          semantic_context: {
            domain: 'web_backend',
            terms: {
              JWT: 'JSON Web Token 无状态认证',
              长术语: 'X'.repeat(45),
            },
            constraints: ['密码至少 8 位'],
            confidence: 0.9,
          },
        },
      }),
    );
    const user = userEvent.setup();
    renderIntents();
    await user.type(screen.getByRole('textbox'), '写一个登录接口');
    await user.click(screen.getByRole('button', { name: /提交意图/ }));

    expect(await screen.findByText('意图解析结果')).toBeInTheDocument();
    expect(screen.getAllByText('code_generation').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('93%')).toBeInTheDocument();
    expect(screen.getByText('FastAPI 登录接口')).toBeInTheDocument();
    expect(screen.getByText('@ui-ux')).toBeInTheDocument();
    expect(screen.getByText('POST /login 登录')).toBeInTheDocument();
    expect(screen.getByText('python')).toBeInTheDocument();
    expect(screen.getByText('fastapi')).toBeInTheDocument();
    expect(screen.getByText('实现登录接口')).toBeInTheDocument();
    expect(screen.getByText('依赖: 1, 2')).toBeInTheDocument();
    expect(screen.getAllByText('语义上下文').length).toBe(1);
    expect(screen.getByText('web_backend')).toBeInTheDocument();
    expect(screen.getByText('(置信度 90%)')).toBeInTheDocument();
    expect(screen.getByText('JWT: JSON Web Token 无状态认证')).toBeInTheDocument();
    expect(screen.getByText(`长术语: ${'X'.repeat(40)}...`)).toBeInTheDocument();
    expect(screen.getByText('密码至少 8 位')).toBeInTheDocument();
    expect(screen.getByText('历史意图')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '创建任务并执行' }));
    expect(await screen.findByText('任务已创建并启动执行：started')).toBeInTheDocument();
    expect(createTaskMock).toHaveBeenCalledWith('intent-1', 'flash');
    expect(startTaskMock).toHaveBeenCalledWith('task-1234567890abc');
    expect(await screen.findByText('任务已创建: task-1234567...')).toBeInTheDocument();
    // 等创建流程完全结束（loading 状态清除）后再切档
    await waitFor(() => expect(screen.getByRole('button', { name: /重新启动执行/ })).toBeEnabled());

    // 档位：已建任务时切档会清空 taskId，主按钮回到「创建任务并执行」
    await user.click(screen.getByText('Pro · 持久化编排'));
    expect(screen.getByText('Pro：LangGraph 持久化编排、可恢复')).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: /创建任务并执行/ })).toBeInTheDocument();

    await user.click(screen.getByText('Flash · 低延迟'));
    expect(screen.getByText('Flash：原版 DAG，低延迟轻量')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /创建任务并执行/ }));
    expect(createTaskMock).toHaveBeenCalledTimes(2);
    expect(createTaskMock).toHaveBeenLastCalledWith('intent-1', 'flash');
  });

  it('已有 taskId 时重新启动不再创建任务，且执行结果缺少状态时回落 started', async () => {
    submitMock.mockResolvedValue(makeIntent());
    startTaskMock.mockResolvedValue({});
    renderIntents();
    const user = await typeAndSubmit('写一个登录接口');
    expect(await screen.findByText('意图解析结果')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '创建任务并执行' }));
    expect(await screen.findByText('任务已创建并启动执行：started')).toBeInTheDocument();

    // taskId 已存在 → 按钮变为「重新启动执行」，只调用 start
    await user.click(await screen.findByRole('button', { name: /重新启动执行/ }));
    expect(createTaskMock).toHaveBeenCalledTimes(1);
    expect(startTaskMock).toHaveBeenCalledTimes(2);
    expect(startTaskMock).toHaveBeenLastCalledWith('task-1234567890abc');
  });

  it('后端未返回任务 ID 时提示创建失败', async () => {
    submitMock.mockResolvedValue(makeIntent());
    createTaskMock.mockResolvedValue({});
    renderIntents();
    const user = await typeAndSubmit('写一个登录接口');
    await screen.findByText('意图解析结果');
    await user.click(screen.getByRole('button', { name: '创建任务并执行' }));
    expect((await screen.findAllByText('创建任务失败：后端未返回任务 ID')).length).toBeGreaterThan(
      0,
    );
    expect(startTaskMock).not.toHaveBeenCalled();
  });

  it('启动执行失败时展示后端 detail', async () => {
    submitMock.mockResolvedValue(makeIntent());
    startTaskMock.mockRejectedValue({ response: { data: { detail: '并发上限已满' } } });
    renderIntents();
    const user = await typeAndSubmit('写一个登录接口');
    await screen.findByText('意图解析结果');
    await user.click(screen.getByRole('button', { name: '创建任务并执行' }));
    expect((await screen.findAllByText('启动执行失败：并发上限已满')).length).toBeGreaterThan(0);
  });

  it('解析失败时截断超长错误并展示原文', async () => {
    submitMock.mockResolvedValue({
      status: 'failed',
      parsed: { error: 'E'.repeat(305) },
    });
    renderIntents();
    await typeAndSubmit('写一个登录接口');
    const [alert] = await screen.findAllByText(/意图解析失败：E/);
    expect(alert.textContent).toMatch(/…$/);
    expect(alert.textContent!.length).toBe('意图解析失败：'.length + 300 + 1);
  });

  it('解析结果缺少 parsed 时回落通用失败提示', async () => {
    submitMock.mockResolvedValue({ status: 'parsed' });
    renderIntents();
    await typeAndSubmit('写一个登录接口');
    expect((await screen.findAllByText('意图解析失败，请修改描述后重试')).length).toBeGreaterThan(
      0,
    );
  });

  it('提交异常时依次展示 detail、Error.message 与兜底文案', async () => {
    submitMock.mockRejectedValueOnce({ response: { data: { detail: '后端爆炸' } } });
    renderIntents();
    await typeAndSubmit('意图一');
    expect((await screen.findAllByText('提交意图失败：后端爆炸')).length).toBeGreaterThan(0);

    submitMock.mockRejectedValueOnce(new Error('网络中断'));
    await userEvent.setup().click(screen.getByRole('button', { name: /提交意图/ }));
    expect((await screen.findAllByText('提交意图失败：网络中断')).length).toBeGreaterThan(0);

    submitMock.mockRejectedValueOnce('oops');
    await userEvent.setup().click(screen.getByRole('button', { name: /提交意图/ }));
    expect((await screen.findAllByText('提交意图失败：请检查后端服务')).length).toBeGreaterThan(0);
  });

  it('创建新项目成功后刷新项目列表并提交项目名称', async () => {
    submitMock.mockResolvedValue(makeIntent());
    const user = userEvent.setup();
    renderIntents();
    await user.type(screen.getByRole('textbox'), '写一个登录接口');
    await user.click(screen.getByLabelText('创建新项目'));
    await user.type(screen.getByPlaceholderText('输入新项目名称'), '新项目');
    await user.click(screen.getByRole('button', { name: /提交意图/ }));
    expect(await screen.findByText('意图解析结果')).toBeInTheDocument();
    expect(submitMock).toHaveBeenCalledWith('写一个登录接口', undefined, '新项目');
    expect(projectListMock).toHaveBeenCalledTimes(2);
    expect(screen.getByLabelText('创建新项目')).not.toBeChecked();
  });

  it('选择关联项目后提交并隐藏未选择提示', async () => {
    projectListMock.mockResolvedValue([
      { id: 'p1', name: '演示项目', files: [], file_count: 0, total_size: 0, created_at: '' },
    ]);
    submitMock.mockResolvedValue(makeIntent());
    const user = userEvent.setup();
    renderIntents();
    expect(
      screen.getByText('不选项目也可以提交：执行完成后会自动建一个项目存放生成的文件'),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('combobox'));
    await user.click(await screen.findByText('演示项目'));
    expect(
      screen.queryByText('不选项目也可以提交：执行完成后会自动建一个项目存放生成的文件'),
    ).not.toBeInTheDocument();

    await user.type(screen.getByRole('textbox'), '写一个登录接口');
    await user.click(screen.getByRole('button', { name: /提交意图/ }));
    expect(await screen.findByText('意图解析结果')).toBeInTheDocument();
    expect(submitMock).toHaveBeenCalledWith('写一个登录接口', 'p1', undefined);
  });

  it('读取与写入档位偏好异常时降级为 Flash', () => {
    const real = window.localStorage;
    const fake = {
      getItem: (key: string) => {
        if (key === 'iacp-runtime-profile') throw new Error('blocked');
        return real.getItem(key);
      },
      setItem: (key: string, value: string) => {
        if (key === 'iacp-runtime-profile') throw new Error('quota');
        real.setItem(key, value);
      },
      removeItem: (key: string) => real.removeItem(key),
      clear: () => real.clear(),
      key: (index: number) => real.key(index),
      get length() {
        return real.length;
      },
    };
    Object.defineProperty(window, 'localStorage', { configurable: true, value: fake });
    renderIntents();
    expect(screen.getByText('Flash：原版 DAG，低延迟轻量')).toBeInTheDocument();
    expect(projectListMock).toHaveBeenCalled();
    Object.defineProperty(window, 'localStorage', { configurable: true, value: real });
  });

  it('从 localStorage 读取上次档位为 Pro', async () => {
    localStorage.setItem('iacp-runtime-profile', 'pro');
    renderIntents();
    expect(screen.getByText('Pro：LangGraph 持久化编排、可恢复')).toBeInTheDocument();
    await userEvent.setup().click(screen.getByText('Flash · 低延迟'));
    expect(localStorage.getItem('iacp-runtime-profile')).toBe('flash');
  });

  it('检测到离线草稿时可恢复或丢弃', async () => {
    localStorage.setItem(
      'iacp_draft_intent-input',
      JSON.stringify({ value: '上次没提交的内容', savedAt: Date.now() }),
    );
    const user = userEvent.setup();
    const first = renderIntents();
    expect(await screen.findByText('检测到未提交的草稿')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /恢\s*复/ }));
    expect(screen.getByRole('textbox')).toHaveValue('上次没提交的内容');
    expect(screen.queryByText('检测到未提交的草稿')).not.toBeInTheDocument();
    first.unmount();

    localStorage.setItem(
      'iacp_draft_intent-input',
      JSON.stringify({ value: '再次出现的草稿', savedAt: Date.now() }),
    );
    renderIntents();
    await user.click(await screen.findByRole('button', { name: /丢\s*弃/ }));
    expect(screen.queryByText('检测到未提交的草稿')).not.toBeInTheDocument();
    expect(localStorage.getItem('iacp_draft_intent-input')).toBeNull();
  });

  it('点击技能触发词写入输入框且不重复插入', async () => {
    triggersMock.mockResolvedValue([
      {
        name: 'ui',
        trigger: '@ui-ux-pro-max',
        display_name: 'UI',
        description: '界面设计',
      },
      { name: 'docs', trigger: '@docs' },
      { name: 'nodesc', trigger: '@nodesc', description: '只有描述没有显示名' },
    ]);
    const user = userEvent.setup();
    renderIntents();
    expect(
      await screen.findByText('@ui-ux-pro-max', { selector: 'span.ant-tag' }),
    ).toBeInTheDocument();

    await user.click(screen.getByText('@ui-ux-pro-max', { selector: 'span.ant-tag' }));
    expect(screen.getByRole('textbox')).toHaveValue('@ui-ux-pro-max');

    // 重复点击同一技能不应重复插入
    await user.click(screen.getByText('@ui-ux-pro-max', { selector: 'span.ant-tag' }));
    expect(screen.getByRole('textbox')).toHaveValue('@ui-ux-pro-max');

    await user.type(screen.getByRole('textbox'), ' 登录');
    await user.click(screen.getByText('@docs', { selector: 'span.ant-tag' }));
    expect(screen.getByRole('textbox')).toHaveValue('@ui-ux-pro-max 登录 @docs');
  });

  it('解析中展示加载态，完成后隐藏', async () => {
    let resolveSubmit: (value: Intent) => void = () => {};
    submitMock.mockImplementation(
      () =>
        new Promise<Intent>((resolve) => {
          resolveSubmit = resolve;
        }),
    );
    const user = userEvent.setup();
    renderIntents();
    await user.type(screen.getByRole('textbox'), '写一个登录接口');
    await user.click(screen.getByRole('button', { name: /提交意图/ }));
    expect(document.querySelector('.ant-spin')).not.toBeNull();
    expect(screen.getByRole('button', { name: /解析中/ })).toHaveClass('ant-btn-loading');

    await act(async () => {
      resolveSubmit(makeIntent());
    });
    expect(await screen.findByText('意图解析结果')).toBeInTheDocument();
    expect(document.querySelector('.ant-spin')).toBeNull();
  });

  it('历史意图只保留解析结果字段，点击可回填当前意图', async () => {
    submitMock.mockResolvedValueOnce(makeIntent({ user_input: '第一个意图' }));
    submitMock.mockResolvedValueOnce(
      makeIntent({
        id: 'intent-2',
        user_input: '第二个意图',
        status: 'parsed',
        parsed: { target_description: '缺少意图类型的解析结果' } as Intent['parsed'],
      }),
    );
    renderIntents();
    const user = await typeAndSubmit('第一个意图');
    await screen.findByText('意图解析结果');
    await user.click(screen.getByRole('button', { name: /提交意图/ }));
    await waitForHistory('第二个意图');

    expect(screen.getAllByText('parsed').length).toBeGreaterThanOrEqual(2);
    await user.click(screen.getByText('第一个意图', { selector: 'span.ant-typography' }));
    expect(screen.getByText('FastAPI 登录接口')).toBeInTheDocument();
  });

  it('语义上下文为空且置信度缺失时只渲染基础字段', async () => {
    submitMock.mockResolvedValue(
      makeIntent({
        parsed: {
          ...makeIntent().parsed!,
          confidence: undefined as unknown as number,
          semantic_context: undefined,
        },
        semantic_context: {
          domain: 'domain_only',
          terms: undefined as unknown as Record<string, string>,
          constraints: undefined as unknown as string[],
          confidence: undefined as unknown as number,
        },
      }),
    );
    renderIntents();
    await typeAndSubmit('写一个登录接口');
    expect(await screen.findByText('domain_only')).toBeInTheDocument();
    expect(screen.getByText('(置信度 -)')).toBeInTheDocument();
    expect(screen.queryByText('术语解释：')).not.toBeInTheDocument();
    expect(screen.queryByText('非功能约束：')).not.toBeInTheDocument();
  });

  it('无解析上下文时不渲染语义上下文区块', async () => {
    submitMock.mockResolvedValue(
      makeIntent({
        parsed: {
          ...makeIntent().parsed!,
          semantic_context: undefined,
        },
      }),
    );
    renderIntents();
    await typeAndSubmit('写一个登录接口');
    await screen.findByText('意图解析结果');
    expect(screen.queryByText('语义上下文')).not.toBeInTheDocument();
    expect(screen.getByText('未显式指定（仅注入角色核心技能）')).toBeInTheDocument();
  });
});

async function waitForHistory(text: string) {
  expect(await screen.findByText(text)).toBeInTheDocument();
}
