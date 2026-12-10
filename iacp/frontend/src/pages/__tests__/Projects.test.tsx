import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import Projects from '../Projects';
import { I18nProvider } from '../../i18n';
import type { Project } from '../../types';

const listMock = vi.fn();
const uploadMock = vi.fn();
const deleteMock = vi.fn();
const renameMock = vi.fn();
const verifyMock = vi.fn();
const resumeMock = vi.fn();
const chunkedUploadMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    projectApi: {
      ...actual.projectApi,
      list: (...args: unknown[]) => listMock(...args),
      upload: (...args: unknown[]) => uploadMock(...args),
      delete: (...args: unknown[]) => deleteMock(...args),
      rename: (...args: unknown[]) => renameMock(...args),
      verify: (...args: unknown[]) => verifyMock(...args),
    },
    executionApi: {
      ...actual.executionApi,
      resume: (...args: unknown[]) => resumeMock(...args),
    },
    uploadApi: {
      ...actual.uploadApi,
      chunkedUpload: (...args: unknown[]) => chunkedUploadMock(...args),
    },
  };
});

function renderProjects() {
  return render(
    <I18nProvider>
      <AntApp>
        <MemoryRouter>
          <Projects />
        </MemoryRouter>
      </AntApp>
    </I18nProvider>,
  );
}

function makeFile(name: string, size = 10) {
  const file = new File(['x'], name, { lastModified: 1 });
  Object.defineProperty(file, 'size', { value: size });
  return file;
}

function baseProject(overrides: Partial<Project> = {}): Project {
  return {
    id: 'p1',
    name: '演示项目',
    description: '演示描述',
    file_count: 2,
    total_size: 2048,
    created_at: '2026-11-01T02:00:00Z',
    status: 'ready',
    files: [
      { path: 'a.py', size: 120, valid: true },
      {
        path: 'b.py',
        size: 2048,
        valid: false,
        syntax_error: '语法坏了',
        conflict: true,
        owners: ['n1'],
      },
    ],
    ...overrides,
  };
}

async function rowOf(name: string): Promise<HTMLElement> {
  const cell = await screen.findByText(name);
  return cell.closest('tr') as HTMLElement;
}

describe('项目列表页', () => {
  beforeEach(() => {
    listMock.mockReset();
    uploadMock.mockReset();
    deleteMock.mockReset();
    renameMock.mockReset();
    verifyMock.mockReset();
    resumeMock.mockReset();
    chunkedUploadMock.mockReset();
    listMock.mockResolvedValue([baseProject()]);
    uploadMock.mockResolvedValue({ name: 'demo', file_count: 1 });
    deleteMock.mockResolvedValue(undefined);
    renameMock.mockResolvedValue(undefined);
    verifyMock.mockResolvedValue(baseProject());
    resumeMock.mockResolvedValue({ resumed_nodes: [] });
  });

  it('加载项目列表并格式化大小、状态与文件信息', async () => {
    listMock.mockResolvedValue([
      baseProject({ verify: { degraded: ['未做类型检查'] } }),
      baseProject({
        id: 'p2',
        name: '半成品项目',
        description: '',
        total_size: 500,
        file_count: 0,
        files: [],
        status: 'partial',
        status_detail: {
          message: '任务中断',
          failed_nodes: [{ node: 'n1', description: '生成接口' }],
          verify_stale: true,
        },
        verify: { degraded: ['缺依赖'] },
      }),
      baseProject({
        id: 'p3',
        name: '未知状态项目',
        total_size: 5 * 1024 * 1024,
        status: 'weird',
        files: [],
      }),
      baseProject({
        id: 'p4',
        name: '未标记项目',
        total_size: 0,
        status: undefined,
        files: [],
      }),
    ]);
    renderProjects();
    expect(await screen.findByText('演示项目')).toBeInTheDocument();
    expect(screen.getByText('就绪·未全验')).toBeInTheDocument();
    expect(screen.getByText('2.0 KB')).toBeInTheDocument();
    expect(screen.getByText('500 B')).toBeInTheDocument();
    expect(screen.getByText('5.0 MB')).toBeInTheDocument();
    expect(screen.getByText('半成品·未全验')).toBeInTheDocument();
    expect(screen.getAllByText('就绪').length).toBe(2);
    expect(screen.getByText('共 4 个项目')).toBeInTheDocument();
  });

  it('列表为空时展示空态', async () => {
    listMock.mockResolvedValue([]);
    renderProjects();
    expect((await screen.findAllByText('No data')).length).toBeGreaterThan(0);
  });

  it('加载列表失败时提示', async () => {
    listMock.mockRejectedValue(new Error('boom'));
    renderProjects();
    expect(await screen.findByText('加载项目列表失败')).toBeInTheDocument();
  });

  it('上传单个小文件时自动填充项目名并提交', async () => {
    const user = userEvent.setup();
    const { container } = renderProjects();
    await screen.findByText('演示项目');
    const input = container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement;
    fireEvent.change(input, { target: { files: [makeFile('demo.zip')] } });
    expect(await screen.findByText(/已选择/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByDisplayValue('demo')).toBeInTheDocument());
    const nameInput = screen.getByPlaceholderText('输入项目名称（可选，留空自动生成）');
    await user.type(nameInput, '-v2');
    expect(screen.getByDisplayValue('demo-v2')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    await waitFor(() => expect(uploadMock).toHaveBeenCalledTimes(1));
    expect(uploadMock.mock.calls[0][0]).toBeInstanceOf(File);
    expect(uploadMock.mock.calls[0][1]).toBe('demo-v2');
    expect(await screen.findByText(/上传成功/)).toBeInTheDocument();
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(1));
  });

  it('上传多个文件时展示相对路径并在超过 5 个时只显示数量', async () => {
    const user = userEvent.setup();
    const { container } = renderProjects();
    await screen.findByText('演示项目');
    const input = container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement;
    const withPath = makeFile('a.py');
    Object.defineProperty(withPath, 'webkitRelativePath', { value: 'src/a.py' });
    fireEvent.change(input, { target: { files: [withPath, makeFile('b.py')] } });
    expect(await screen.findByText(/src\/a\.py/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /取消/ }));
    await waitFor(() => expect(screen.queryByText(/已选择/)).not.toBeInTheDocument());

    const six = Array.from({ length: 6 }, (_, i) => makeFile(`f${i}.py`));
    const inputAgain = container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement;
    fireEvent.change(inputAgain, { target: { files: six } });
    await screen.findByText(/已选择/);
    expect(screen.queryByText(/f0\.py/)).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    await waitFor(() => expect(uploadMock).toHaveBeenCalledTimes(1));
    expect(Array.isArray(uploadMock.mock.calls[0][0])).toBe(true);
    expect((uploadMock.mock.calls[0][0] as File[]).length).toBe(6);
    expect(uploadMock.mock.calls[0][1]).toBeUndefined();
  });

  it('分片上传展示进度并成功创建项目', async () => {
    const user = userEvent.setup();
    let resolveChunked: (v: unknown) => void = () => {};
    chunkedUploadMock.mockImplementation(
      (_file: File, opts: { onProgress?: (r: number, t: number) => void }) => {
        opts.onProgress?.(1, 2);
        return new Promise((resolve) => {
          resolveChunked = resolve;
        });
      },
    );
    const { container } = renderProjects();
    await screen.findByText('演示项目');
    const big = makeFile('big.zip', 21 * 1024 * 1024);
    fireEvent.change(container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement, {
      target: { files: [big] },
    });
    await screen.findByText(/已选择/);
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    expect(await screen.findByText('1/2 片')).toBeInTheDocument();
    expect(screen.getByText(/分片上传中/)).toBeInTheDocument();
    await act(async () => {
      resolveChunked({
        session: { filename: 'big.zip' },
        project_id: 'p9',
        resumed: false,
        received_before: 0,
      });
    });
    expect(await screen.findByText('项目 "big.zip" 分片上传成功并已创建项目')).toBeInTheDocument();
  });

  it('分片续传完成时使用 session 缺失的文件名回退', async () => {
    const user = userEvent.setup();
    chunkedUploadMock.mockResolvedValue({
      project_id: 'p9',
      resumed: true,
      received_before: 2,
    });
    const { container } = renderProjects();
    await screen.findByText('演示项目');
    fireEvent.change(container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement, {
      target: { files: [makeFile('resume.zip', 22 * 1024 * 1024)] },
    });
    await screen.findByText(/已选择/);
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    expect(
      await screen.findByText('续传完成：项目 "resume.zip" 分片上传成功并已创建项目'),
    ).toBeInTheDocument();
  });

  it('分片上传被取消时提示可续传且不再上传小文件', async () => {
    const user = userEvent.setup();
    chunkedUploadMock.mockImplementation(
      (
        _file: File,
        opts: { signal?: AbortSignal; onProgress?: (r: number, t: number) => void },
      ) => {
        opts.onProgress?.(1, 2);
        return new Promise((_resolve, reject) => {
          opts.signal?.addEventListener('abort', () => {
            const err = new Error('aborted');
            err.name = 'AbortError';
            reject(err);
          });
        });
      },
    );
    const { container } = renderProjects();
    await screen.findByText('演示项目');
    fireEvent.change(container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement, {
      target: { files: [makeFile('big.zip', 21 * 1024 * 1024), makeFile('small.py')] },
    });
    await screen.findByText(/已选择/);
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    // 进度条只有在 onProgress 被调用后才出现；此处直接用取消按钮前先等待一次渲染
    await waitFor(() => expect(chunkedUploadMock).toHaveBeenCalled());
    const cancelBtn = await screen.findByRole('button', { name: '取消上传' });
    await user.click(cancelBtn);
    expect(
      await screen.findByText('分片上传已取消，重新选择同一文件可从断点续传'),
    ).toBeInTheDocument();
    expect(uploadMock).not.toHaveBeenCalled();
  });

  it('axios 取消码同样按用户取消处理', async () => {
    const user = userEvent.setup();
    chunkedUploadMock.mockRejectedValue({ code: 'ERR_CANCELED' });
    const { container } = renderProjects();
    await screen.findByText('演示项目');
    fireEvent.change(container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement, {
      target: { files: [makeFile('big.zip', 21 * 1024 * 1024)] },
    });
    await screen.findByText(/已选择/);
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    expect(
      await screen.findByText('分片上传已取消，重新选择同一文件可从断点续传'),
    ).toBeInTheDocument();
  });

  it('分片上传失败时提示错误', async () => {
    const user = userEvent.setup();
    chunkedUploadMock.mockRejectedValue(new Error('network'));
    const { container } = renderProjects();
    await screen.findByText('演示项目');
    fireEvent.change(container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement, {
      target: { files: [makeFile('big.zip', 21 * 1024 * 1024)] },
    });
    await screen.findByText(/已选择/);
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    expect(
      await screen.findByText('上传失败：大文件中断后重新选择同一文件可从断点续传'),
    ).toBeInTheDocument();
  });

  it('普通上传失败时提示错误', async () => {
    const user = userEvent.setup();
    uploadMock.mockRejectedValue(new Error('boom'));
    const { container } = renderProjects();
    await screen.findByText('演示项目');
    fireEvent.change(container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement, {
      target: { files: [makeFile('demo.zip')] },
    });
    await screen.findByText(/已选择/);
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    expect(
      await screen.findByText('上传失败：大文件中断后重新选择同一文件可从断点续传'),
    ).toBeInTheDocument();
  });

  it('删除项目成功后会从列表移除', async () => {
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /删除/ }));
    const confirm = await screen.findByRole('button', { name: /OK/ });
    await user.click(confirm);
    await waitFor(() => expect(deleteMock).toHaveBeenCalledWith('p1'));
    expect(await screen.findByText('项目已删除')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('演示项目')).not.toBeInTheDocument());
  });

  it('删除项目失败时提示', async () => {
    const user = userEvent.setup();
    deleteMock.mockRejectedValue(new Error('boom'));
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /删除/ }));
    await user.click(await screen.findByRole('button', { name: /OK/ }));
    expect(await screen.findByText('删除失败')).toBeInTheDocument();
  });

  it('重命名项目成功后刷新列表', async () => {
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getAllByRole('button')[0]);
    const input = screen.getByDisplayValue('演示项目');
    await user.clear(input);
    await user.type(input, '新名字');
    await user.keyboard('{Enter}');
    await waitFor(() => expect(renameMock).toHaveBeenCalledWith('p1', '新名字'));
    expect(await screen.findByText('项目名称已更新')).toBeInTheDocument();
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(1));
  });

  it('重命名为空白时忽略提交', async () => {
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getAllByRole('button')[0]);
    const input = screen.getByDisplayValue('演示项目');
    await user.clear(input);
    await user.click(document.body);
    await waitFor(() => expect(screen.queryByDisplayValue('演示项目')).not.toBeInTheDocument());
    expect(renameMock).not.toHaveBeenCalled();
  });

  it('重命名失败时提示', async () => {
    const user = userEvent.setup();
    renameMock.mockRejectedValue(new Error('boom'));
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getAllByRole('button')[0]);
    const input = screen.getByDisplayValue('演示项目');
    await user.type(input, 'X');
    await user.keyboard('{Enter}');
    expect(await screen.findByText('重命名失败')).toBeInTheDocument();
  });

  it('详情展示半成品失败节点、过期结论并支持重新验证', async () => {
    const user = userEvent.setup();
    const partial = baseProject({
      id: 'p2',
      name: '半成品项目',
      description: '',
      status: 'partial',
      status_detail: {
        message: '任务中断',
        failed_nodes: [
          { node: 'n1', description: '生成接口' },
          { node: 'n2', description: '写测试', error: '超时' },
        ],
        verify_stale: true,
      },
      verify: { degraded: ['缺依赖'] },
    });
    listMock.mockResolvedValue([
      partial,
      baseProject({ id: 'p9', name: '其他项目', status: 'ready' }),
    ]);
    verifyMock
      .mockResolvedValueOnce(baseProject({ id: 'p2', name: '半成品项目', status: 'ready' }))
      .mockResolvedValueOnce(baseProject({ id: 'p2', name: '半成品项目', status: 'unverified' }))
      .mockResolvedValueOnce(baseProject({ id: 'p2', name: '半成品项目', status: 'partial' }))
      .mockResolvedValueOnce(baseProject({ id: 'p2', name: '半成品项目', status: 'broken' }));
    renderProjects();
    const row = await rowOf('半成品项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    expect(
      await screen.findByText('这是半成品项目：任务中断，已完成节点的代码已保留'),
    ).toBeInTheDocument();
    expect(screen.getByText(/节点 n1（生成接口）失败：未知原因/)).toBeInTheDocument();
    expect(screen.getByText(/节点 n2（写测试）失败：超时/)).toBeInTheDocument();
    expect(screen.getByText('结论已过期')).toBeInTheDocument();
    expect(screen.getByText('任务中断')).toBeInTheDocument();
    expect(screen.getByText('编译通过，但未完成完整验证')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /重新验证/ }));
    expect(await screen.findByText('重新验证通过：编译无错误')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /重新验证/ }));
    expect(
      await screen.findByText('当前文件编译无错误，但验证有缺口（未做类型/启动检查），结论不完整'),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /重新验证/ }));
    expect(
      await screen.findByText('当前文件编译通过，但项目仍不完整（有节点没跑完）'),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /重新验证/ }));
    expect(await screen.findByText('重新验证未通过，请看下方错误详情')).toBeInTheDocument();
  });

  it('重新验证失败时提示后端详情或通用错误', async () => {
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    verifyMock.mockRejectedValueOnce({ response: { data: { detail: '自定义验证错误' } } });
    await user.click(await screen.findByRole('button', { name: /重新验证/ }));
    expect(await screen.findByText('自定义验证错误')).toBeInTheDocument();

    verifyMock.mockRejectedValueOnce(new Error('boom'));
    await user.click(screen.getByRole('button', { name: /重新验证/ }));
    expect(await screen.findByText('重新验证失败')).toBeInTheDocument();
  });

  it('详情展示验证未通过的历史文件与阶段错误，缺少 task_id 时提示手动重跑', async () => {
    const user = userEvent.setup();
    listMock.mockResolvedValue([
      baseProject({
        id: 'b1',
        name: '坏项目',
        description: '',
        status: 'broken',
        file_count: 0,
        files: [],
        verify: {
          stages: [
            { name: 'compile', ok: false, errors: ['E1'] },
            { name: 'test', ok: false },
          ],
          errors: ['不应展示'],
        },
        status_detail: {
          legacy_broken_files: ['old.py'],
          broken_nodes: ['n1', 'n2'],
          broken_files: ['a.py', 'b.py'],
        },
      }),
    ]);
    renderProjects();
    const row = await rowOf('坏项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    expect(await screen.findByText('验证未通过：文件都在，但编译或测试没过')).toBeInTheDocument();
    expect(screen.getByText(/其中 1 个是历史文件/)).toBeInTheDocument();
    expect(screen.getByText('[compile] E1')).toBeInTheDocument();
    expect(screen.queryByText('[test] undefined')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /自动修复（只重跑 2 个节点）/ }));
    expect(
      await screen.findByText('找不到对应的任务（可能是历史数据），请到任务页手动重跑'),
    ).toBeInTheDocument();
    expect(resumeMock).not.toHaveBeenCalled();
  });

  it('验证未通过且阶段全部通过时展示汇总错误，自动修复成功后关闭详情', async () => {
    const user = userEvent.setup();
    resumeMock.mockResolvedValueOnce({});
    resumeMock.mockResolvedValue({ resumed_nodes: [{}, {}] });
    listMock.mockResolvedValue([
      baseProject({
        id: 'b2',
        name: '可修复项目',
        description: '',
        status: 'broken',
        file_count: 0,
        files: [],
        verify: { stages: [{ name: 'compile', ok: true }], errors: ['E2'], degraded: [] },
        status_detail: { broken_nodes: ['n1', 'n2'], broken_files: [], task_id: 't1' },
      }),
    ]);
    renderProjects();
    const row = await rowOf('可修复项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    expect(await screen.findByText('E2')).toBeInTheDocument();
    expect(screen.getByText(/相关文件/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /自动修复（只重跑 2 个节点）/ }));
    expect(await screen.findByText('已提交修复：重跑 0 个节点，进度见任务页')).toBeInTheDocument();

    const rowAgain = await rowOf('可修复项目');
    await user.click(within(rowAgain).getByRole('button', { name: /详情/ }));
    await user.click(await screen.findByRole('button', { name: /自动修复（只重跑 2 个节点）/ }));
    await waitFor(() => expect(resumeMock).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('已提交修复：重跑 2 个节点，进度见任务页')).toBeInTheDocument();
  });

  it('自动修复失败时提示后端详情或通用错误', async () => {
    const user = userEvent.setup();
    listMock.mockResolvedValue([
      baseProject({
        id: 'b3',
        name: '修复失败项目',
        description: '',
        status: 'broken',
        file_count: 0,
        files: [],
        status_detail: { broken_nodes: ['n1'], broken_files: ['a.py'], task_id: 't3' },
      }),
    ]);
    resumeMock.mockRejectedValueOnce({ response: { data: { detail: '修复接口异常' } } });
    renderProjects();
    const row = await rowOf('修复失败项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    await user.click(await screen.findByRole('button', { name: /自动修复（只重跑 1 个节点）/ }));
    expect(await screen.findByText('修复接口异常')).toBeInTheDocument();

    resumeMock.mockRejectedValueOnce(new Error('boom'));
    await user.click(screen.getByRole('button', { name: /自动修复（只重跑 1 个节点）/ }));
    expect(await screen.findByText('提交修复失败')).toBeInTheDocument();
  });

  it('详情展示文件来源、冲突、语法错误与关闭弹窗', async () => {
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    expect(await screen.findByText('多节点冲突')).toBeInTheDocument();
    expect(screen.getByText('语法错误')).toBeInTheDocument();
    expect(screen.getByText('OK')).toBeInTheDocument();
    expect(screen.getByText('n1')).toBeInTheDocument();
    expect(screen.getByText('-')).toBeInTheDocument();
    const closeBtn = document.querySelector('.ant-modal-close') as HTMLElement;
    await user.click(closeBtn);
  });

  it('点击 IDE 按钮跳转到编辑器', async () => {
    const user = userEvent.setup();
    render(
      <I18nProvider>
        <AntApp>
          <MemoryRouter initialEntries={['/']}>
            <Routes>
              <Route path="/" element={<Projects />} />
              <Route path="/ide" element={<div>IDE 页面</div>} />
            </Routes>
          </MemoryRouter>
        </AntApp>
      </I18nProvider>,
    );
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /IDE/ }));
    expect(await screen.findByText('IDE 页面')).toBeInTheDocument();
  });
});
