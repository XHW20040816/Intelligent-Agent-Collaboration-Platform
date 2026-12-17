import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Skills from '../Skills';
import { I18nProvider } from '../../i18n';

const listMock = vi.fn();
const createMock = vi.fn();
const updateMock = vi.fn();
const deleteMock = vi.fn();
const toggleMock = vi.fn();
const uploadMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    skillApi: {
      ...actual.skillApi,
      list: (...args: unknown[]) => listMock(...args),
      create: (...args: unknown[]) => createMock(...args),
      update: (...args: unknown[]) => updateMock(...args),
      delete: (...args: unknown[]) => deleteMock(...args),
      toggle: (...args: unknown[]) => toggleMock(...args),
      upload: (...args: unknown[]) => uploadMock(...args),
    },
  };
});

const skillA = {
  id: 's1',
  name: 'code_review',
  display_name: '代码审查',
  description: '审查代码质量',
  enabled: true,
  content: 'x'.repeat(2100),
  config: { level: 'strict' },
  created_at: '2026-11-01T02:00:00Z',
  updated_at: '2026-11-02T03:04:05Z',
};

const skillB = {
  id: 's2',
  name: 'doc_writer',
  display_name: '文档写作',
  description: '',
  enabled: false,
  content: '',
  config: {},
  created_at: '2026-11-03T02:00:00Z',
  updated_at: '2026-11-04T03:04:05Z',
};

// 带附属资源包的技能：files 体积可达数十万字符，不能塞进 JSON 编辑框
const skillWithFiles = {
  ...skillB,
  id: 's3',
  name: 'thesis_workbench',
  display_name: '论文工作台',
  config: {
    agent_types: ['doc_agent'],
    core_for: [],
    files: { 'scripts/build.py': 'print(1)' },
  },
};

function renderSkills() {
  return render(
    <I18nProvider>
      <AntApp>
        <Skills />
      </AntApp>
    </I18nProvider>,
  );
}

async function rowOf(name: string): Promise<HTMLElement> {
  const cell = await screen.findByText(name);
  return cell.closest('tr') as HTMLElement;
}

function buttonWithIcon(row: HTMLElement, icon: string): HTMLElement {
  return within(row)
    .getAllByRole('button')
    .find((btn) => btn.querySelector(`.anticon-${icon}`)) as HTMLElement;
}

describe('技能配置页', () => {
  beforeEach(() => {
    listMock.mockReset();
    createMock.mockReset();
    updateMock.mockReset();
    deleteMock.mockReset();
    toggleMock.mockReset();
    uploadMock.mockReset();
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'admin', role: 'admin' }));
    listMock.mockResolvedValue([skillA, skillB]);
    createMock.mockResolvedValue({});
    updateMock.mockResolvedValue({});
    deleteMock.mockResolvedValue(undefined);
    toggleMock.mockResolvedValue({ ...skillA, enabled: false });
    uploadMock.mockResolvedValue({ display_name: '导入的技能' });
  });

  it('加载并展示技能列表的标识、内容长度与状态', async () => {
    renderSkills();
    expect(await screen.findByText('代码审查')).toBeInTheDocument();
    expect(screen.getByText('code_review')).toBeInTheDocument();
    expect(screen.getByText('2100 字符')).toBeInTheDocument();
    expect(screen.getByText('无')).toBeInTheDocument();
    expect(screen.getByText('启用')).toBeInTheDocument();
    expect(screen.getByText('禁用')).toBeInTheDocument();
    expect(screen.getByText(/2026-11-02/)).toBeInTheDocument();
    expect(screen.getByText('@code_review')).toBeInTheDocument();
  });

  it('非管理员只读，不展示新建、上传与操作按钮', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'bob', role: 'user' }));
    renderSkills();
    expect(await screen.findByText('代码审查')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /新建技能/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /上传 SKILL\.md/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('switch')).not.toBeInTheDocument();
    expect(screen.getAllByText('只读').length).toBe(2);
  });

  it('列表加载失败时记录错误但不影响页面渲染', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    listMock.mockRejectedValue(new Error('boom'));
    renderSkills();
    await waitFor(() => expect(errorSpy).toHaveBeenCalled());
    expect(screen.getByText('技能配置管理')).toBeInTheDocument();
    errorSpy.mockRestore();
  });

  it('详情弹窗展示完整信息、截断提示与空内容提示', async () => {
    const user = userEvent.setup();
    renderSkills();
    await user.click(await screen.findByText('代码审查'));
    expect(await screen.findByText('技能详情')).toBeInTheDocument();
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).getByText('code_review')).toBeInTheDocument();
    expect(within(dialog).getByText('审查代码质量')).toBeInTheDocument();
    expect(within(dialog).getByText(/内容已截断 \(共 2100 字符\)/)).toBeInTheDocument();
    expect(within(dialog).getByText(/"level": "strict"/)).toBeInTheDocument();
    expect(within(dialog).getByText(/2026-11-01/)).toBeInTheDocument();

    await user.click(document.querySelector('.ant-modal-close') as HTMLElement);
    const docRow = await rowOf('文档写作');
    await user.click(within(docRow).getByText('文档写作'));
    expect(
      await screen.findByText('暂无 prompt 内容，请上传 SKILL.md 文件或手动填写'),
    ).toBeInTheDocument();
    expect(within(screen.getByRole('dialog')).getByText('-')).toBeInTheDocument();
  });

  it('新建技能时提交 JSON 配置对象', async () => {
    const user = userEvent.setup();
    renderSkills();
    await screen.findByText('代码审查');
    await user.click(screen.getByRole('button', { name: /新建技能/ }));
    await user.type(screen.getByLabelText('技能标识符'), 'new_skill');
    await user.type(screen.getByLabelText('显示名称'), '新技能');
    await user.type(screen.getByLabelText('描述'), '技能描述');
    await user.type(screen.getByLabelText('Prompt 内容（Markdown）'), '# 提示词');
    fireEvent.change(screen.getByLabelText('其他配置参数（JSON）'), {
      target: { value: '{"a":1}' },
    });
    await user.click(screen.getByRole('button', { name: /OK/ }));
    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    expect(createMock).toHaveBeenCalledWith({
      name: 'new_skill',
      display_name: '新技能',
      description: '技能描述',
      enabled: true,
      content: '# 提示词',
      // 角色归属是表字段，即使没勾选也要显式写入空数组——"清空"必须能被表达
      config: { a: 1, agent_types: [], core_for: [] },
    });
    expect(await screen.findByText('已创建技能配置')).toBeInTheDocument();
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(1));
  });

  it('新建技能时非法 JSON 被拦下，不向后端提交坏配置', async () => {
    const user = userEvent.setup();
    renderSkills();
    await screen.findByText('代码审查');
    await user.click(screen.getByRole('button', { name: /新建技能/ }));
    await user.type(screen.getByLabelText('技能标识符'), 'bad_json');
    await user.type(screen.getByLabelText('显示名称'), '坏配置');
    fireEvent.change(screen.getByLabelText('其他配置参数（JSON）'), {
      target: { value: '{oops' },
    });
    await user.click(screen.getByRole('button', { name: /OK/ }));
    // config 是会被后端原样落库的字段：宁可前端拦下，也不要把字符串塞进 JSON 列
    expect(await screen.findByText('「其他配置参数」不是合法 JSON，未提交')).toBeInTheDocument();
    expect(createMock).not.toHaveBeenCalled();
  });

  it('编辑技能时标识符只读且提交时剔除 name', async () => {
    const user = userEvent.setup();
    renderSkills();
    const row = await rowOf('代码审查');
    await user.click(buttonWithIcon(row, 'edit'));
    expect(await screen.findByText('编辑技能配置')).toBeInTheDocument();
    const nameInput = screen.getByLabelText('技能标识符') as HTMLInputElement;
    expect(nameInput).toHaveValue('code_review');
    expect(nameInput).toBeDisabled();
    const displayInput = screen.getByLabelText('显示名称');
    await user.clear(displayInput);
    await user.type(displayInput, '代码审查 2');
    await user.click(screen.getByRole('button', { name: /OK/ }));
    await waitFor(() => expect(updateMock).toHaveBeenCalledTimes(1));
    expect(updateMock.mock.calls[0][0]).toBe('s1');
    expect(updateMock.mock.calls[0][1]).not.toHaveProperty('name');
    expect(updateMock.mock.calls[0][1]).toMatchObject({ display_name: '代码审查 2' });
    expect(await screen.findByText('已更新技能配置')).toBeInTheDocument();
  });

  it('编辑带资源包的技能时保留 files，且不把它塞进 JSON 编辑框', async () => {
    listMock.mockResolvedValue([skillWithFiles]);
    const user = userEvent.setup();
    renderSkills();
    const row = await rowOf('论文工作台');
    await user.click(buttonWithIcon(row, 'edit'));
    expect(await screen.findByText('编辑技能配置')).toBeInTheDocument();
    const configBox = screen.getByLabelText('其他配置参数（JSON）') as HTMLTextAreaElement;
    // 资源包不落在编辑框里：否则 300KB base64 既看不了也改不了
    expect(configBox.value).not.toContain('scripts/build.py');
    await user.click(screen.getByRole('button', { name: /OK/ }));
    await waitFor(() => expect(updateMock).toHaveBeenCalledTimes(1));
    expect(updateMock.mock.calls[0][1]).toMatchObject({
      config: {
        agent_types: ['doc_agent'],
        core_for: [],
        files: { 'scripts/build.py': 'print(1)' },
      },
    });
  });

  it('删除技能前需要确认', async () => {
    const user = userEvent.setup();
    renderSkills();
    const row = await rowOf('代码审查');
    await user.click(buttonWithIcon(row, 'delete'));
    await user.click(await screen.findByRole('button', { name: /OK/ }));
    await waitFor(() => expect(deleteMock).toHaveBeenCalledWith('s1'));
    expect(await screen.findByText('已删除技能配置')).toBeInTheDocument();
  });

  it('切换启用状态', async () => {
    const user = userEvent.setup();
    renderSkills();
    const switchEl = await screen.findByRole('switch', { name: '启用 code_review' });
    expect(switchEl).toBeChecked();
    await user.click(switchEl);
    await waitFor(() => expect(toggleMock).toHaveBeenCalledWith('s1'));
    expect(await screen.findByText('已禁用 代码审查')).toBeInTheDocument();
    expect(switchEl).not.toBeChecked();
  });

  it('启用已禁用的技能', async () => {
    const user = userEvent.setup();
    toggleMock.mockResolvedValue({ ...skillB, enabled: true });
    renderSkills();
    const switchEl = await screen.findByRole('switch', { name: '启用 doc_writer' });
    expect(switchEl).not.toBeChecked();
    await user.click(switchEl);
    await waitFor(() => expect(toggleMock).toHaveBeenCalledWith('s2'));
    expect(await screen.findByText('已启用 文档写作')).toBeInTheDocument();
  });

  it('取消新建弹窗不会提交', async () => {
    const user = userEvent.setup();
    renderSkills();
    await screen.findByText('代码审查');
    await user.click(screen.getByRole('button', { name: /新建技能/ }));
    expect(await screen.findByText('新建技能配置')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(createMock).not.toHaveBeenCalled();
  });

  it('上传 SKILL.md 成功与失败都有提示', async () => {
    const { container } = renderSkills();
    await screen.findByText('代码审查');
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, {
      target: { files: [new File(['# skill'], 'SKILL.md', { type: 'text/markdown' })] },
    });
    await waitFor(() => expect(uploadMock).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('已导入技能: 导入的技能')).toBeInTheDocument();

    uploadMock.mockRejectedValueOnce(new Error('boom'));
    fireEvent.change(container.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(['# skill'], 'SKILL.md', { type: 'text/markdown' })] },
    });
    expect(await screen.findByText('文件导入失败')).toBeInTheDocument();
  });
});
