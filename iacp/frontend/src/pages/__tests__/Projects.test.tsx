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
const uploadAbortMock = vi.fn();
const aclMock = vi.fn();
const aclGrantMock = vi.fn();
const aclRevokeMock = vi.fn();
const transferMock = vi.fn();
const userListMock = vi.fn();
const rolesMock = vi.fn();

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
      acl: (...args: unknown[]) => aclMock(...args),
      grantAcl: (...args: unknown[]) => aclGrantMock(...args),
      revokeAcl: (...args: unknown[]) => aclRevokeMock(...args),
      transfer: (...args: unknown[]) => transferMock(...args),
    },
    executionApi: {
      ...actual.executionApi,
      resume: (...args: unknown[]) => resumeMock(...args),
    },
    uploadApi: {
      ...actual.uploadApi,
      chunkedUpload: (...args: unknown[]) => chunkedUploadMock(...args),
      abort: (...args: unknown[]) => uploadAbortMock(...args),
    },
    userApi: {
      ...actual.userApi,
      list: (...args: unknown[]) => userListMock(...args),
      roles: (...args: unknown[]) => rolesMock(...args),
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
    uploadAbortMock.mockReset();
    uploadAbortMock.mockResolvedValue({ aborted: true });
    aclMock.mockReset();
    aclGrantMock.mockReset();
    aclRevokeMock.mockReset();
    transferMock.mockReset();
    userListMock.mockReset();
    rolesMock.mockReset();
    listMock.mockResolvedValue([baseProject()]);
    uploadMock.mockResolvedValue({ name: 'demo', file_count: 1 });
    deleteMock.mockResolvedValue(undefined);
    renameMock.mockResolvedValue(undefined);
    verifyMock.mockResolvedValue(baseProject());
    resumeMock.mockResolvedValue({ resumed_nodes: [] });
    aclMock.mockResolvedValue({ items: [] });
    aclGrantMock.mockResolvedValue({
      id: 'acl9',
      grantee_type: 'user',
      grantee_id: 'u9',
      perm: 'read',
      expires_at: '',
    });
    aclRevokeMock.mockResolvedValue({ deleted: 'acl1' });
    transferMock.mockResolvedValue({ project_id: 'p1', owner_id: 'u2' });
    userListMock.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 100 });
    rolesMock.mockResolvedValue({ items: [], assignable: [] });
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

  it('放弃并清理会中断本地请求并删除服务端分片会话', async () => {
    const user = userEvent.setup();
    chunkedUploadMock.mockImplementation(
      (
        _file: File,
        opts: {
          signal?: AbortSignal;
          onProgress?: (r: number, t: number) => void;
          onSession?: (id: string) => void;
        },
      ) => {
        opts.onSession?.('sess-1');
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
      target: { files: [makeFile('big.zip', 21 * 1024 * 1024)] },
    });
    await screen.findByText(/已选择/);
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    await waitFor(() => expect(chunkedUploadMock).toHaveBeenCalled());

    await user.click(await screen.findByRole('button', { name: /放弃并清理/ }));

    await waitFor(() => expect(uploadAbortMock).toHaveBeenCalledWith('sess-1'));
    expect(await screen.findByText('已放弃本次上传并清理服务端分片')).toBeInTheDocument();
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

  it('详情里按需加载项目 ACL，并展示被授权方与权限', async () => {
    aclMock.mockResolvedValue({
      items: [
        {
          id: 'acl1',
          grantee_type: 'user',
          grantee_id: 'u2',
          perm: 'write',
          actions: ['read', 'write'],
          expires_at: '2027-01-01T00:00:00Z',
        },
        {
          id: 'acl2',
          grantee_type: 'role',
          grantee_id: 'reviewer',
          perm: 'manage',
          expires_at: '',
        },
        {
          id: 'acl3',
          grantee_type: 'user',
          grantee_id: 'u3',
          perm: 'read',
          expires_at: '2020-01-01T00:00:00Z',
        },
        {
          id: 'acl4',
          grantee_type: 'user',
          grantee_id: 'u4',
          perm: 'read',
          not_before: '2099-01-01T00:00:00Z',
          expires_at: '',
        },
      ],
    });
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));

    expect(await screen.findByText('项目访问授权 (ACL)')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /加载授权列表/ }));

    expect(await screen.findByText('u2')).toBeInTheDocument();
    expect(screen.getByText('reviewer')).toBeInTheDocument();
    expect(screen.getByText('manage')).toBeInTheDocument();
    expect(screen.getByText('长期有效')).toBeInTheDocument();
    // 操作白名单非空时逐个展示（write 同时出现在权限列与操作列），空时回落"全部"
    expect(screen.getAllByText('read').length).toBeGreaterThan(0);
    expect(screen.getAllByText('write').length).toBe(2);
    expect(screen.getAllByText('全部').length).toBeGreaterThan(0);
    // 生效窗口三种状态：已过期 / 未生效 / 到期时间
    expect(screen.getByText(/已过期/)).toBeInTheDocument();
    expect(screen.getByText(/起生效/)).toBeInTheDocument();
    expect(screen.getByText(/\d{2}-\d{2} \d{2}:\d{2} 到期/)).toBeInTheDocument();
    expect(aclMock).toHaveBeenCalledWith('p1');
  });

  it('加载 ACL 无权限时提示权限边界', async () => {
    aclMock.mockRejectedValue({ response: { status: 403 } });
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    await user.click(screen.getByRole('button', { name: /加载授权列表/ }));

    expect(
      await screen.findByText('仅所有者、管理员或被授予 manage 权限的成员可查看授权'),
    ).toBeInTheDocument();
  });

  it('转交项目：非管理员手填用户 ID，成功后关闭详情并刷新', async () => {
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    await user.click(screen.getByRole('button', { name: /转\s*交/ }));
    expect(await screen.findByText('转交后你将失去该项目的管理权')).toBeInTheDocument();

    // 空输入不提交
    await user.click(screen.getByRole('button', { name: /确认转交/ }));
    expect(await screen.findByText('请选择或填写目标用户')).toBeInTheDocument();
    expect(transferMock).not.toHaveBeenCalled();

    await user.type(screen.getByPlaceholderText('填写目标用户 ID'), 'u2');
    await user.click(screen.getByRole('button', { name: /确认转交/ }));
    await waitFor(() => expect(transferMock).toHaveBeenCalledWith('p1', 'u2'));
    expect(await screen.findByText('项目已转交，所有权已移交给目标用户')).toBeInTheDocument();
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThanOrEqual(2));
  });

  it('管理员转交时用用户下拉选择，失败展示后端 detail', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    userListMock.mockResolvedValue({
      items: [
        { id: 'u2', username: 'bob', nickname: '鲍勃', role: 'user', status: 'active' },
        { id: 'u3', username: 'off', nickname: '', role: 'user', status: 'disabled' },
      ],
      total: 2,
      page: 1,
      page_size: 100,
    });
    transferMock.mockRejectedValueOnce({
      response: { data: { detail: '项目有排队或执行中的任务' } },
    });
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    await user.click(screen.getByRole('button', { name: /转\s*交/ }));

    // 只列出启用用户（下拉展开后才渲染选项）
    await user.click(screen.getByRole('combobox'));
    expect(await screen.findByText('鲍勃（bob）')).toBeInTheDocument();
    await user.click(screen.getByText('鲍勃（bob）'));
    await user.click(screen.getByRole('button', { name: /确认转交/ }));

    expect(await screen.findByText('项目有排队或执行中的任务')).toBeInTheDocument();
    expect(transferMock).toHaveBeenCalledWith('p1', 'u2');
    localStorage.clear();
  });

  it('新增授权：非管理员手填用户 ID 并选择权限', async () => {
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    await user.click(screen.getByRole('button', { name: /新增授权/ }));

    const dialogs = screen.getAllByRole('dialog');
    const grantDialog = dialogs[dialogs.length - 1];
    await user.type(within(grantDialog).getByPlaceholderText('目标用户 ID'), 'u9');
    await user.click(within(grantDialog).getAllByRole('combobox')[1]);
    await user.click(await screen.findByText('write · 读写'));
    await user.click(within(grantDialog).getByRole('button', { name: /授\s*权/ }));

    await waitFor(() =>
      expect(aclGrantMock).toHaveBeenCalledWith('p1', {
        grantee_type: 'user',
        grantee_id: 'u9',
        perm: 'write',
        expires_at: null,
        not_before: null,
        actions: null,
      }),
    );
    expect((await screen.findAllByText('授权已添加')).length).toBeGreaterThan(0);
    await waitFor(() => expect(aclMock).toHaveBeenCalledWith('p1'));
  });

  it('新增授权失败时展示后端 detail', async () => {
    aclGrantMock.mockRejectedValueOnce({ response: { data: { detail: '被授权用户不存在' } } });
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    await user.click(screen.getByRole('button', { name: /新增授权/ }));

    const dialogs = screen.getAllByRole('dialog');
    const grantDialog = dialogs[dialogs.length - 1];
    await user.type(within(grantDialog).getByPlaceholderText('目标用户 ID'), 'ghost');
    await user.click(within(grantDialog).getByRole('button', { name: /授\s*权/ }));

    expect(await screen.findByText('被授权用户不存在')).toBeInTheDocument();
  });

  it('撤销授权：确认后删除并刷新列表', async () => {
    aclMock.mockResolvedValue({
      items: [
        {
          id: 'acl1',
          grantee_type: 'user',
          grantee_id: 'u2',
          perm: 'write',
          expires_at: '',
        },
      ],
    });
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    await user.click(screen.getByRole('button', { name: /加载授权列表/ }));
    await screen.findByText('u2');

    await user.click(screen.getByRole('button', { name: /撤\s*销/ }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));

    await waitFor(() => expect(aclRevokeMock).toHaveBeenCalledWith('p1', 'acl1'));
    expect((await screen.findAllByText('授权已撤销')).length).toBeGreaterThan(0);
  });

  it('ACL 接口缺省 items 时展示空态，通用错误回退默认文案', async () => {
    aclMock.mockResolvedValueOnce({});
    aclMock.mockRejectedValueOnce({ response: { data: {} } });
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));

    await user.click(screen.getByRole('button', { name: /加载授权列表/ }));
    expect(
      await screen.findByText('暂无额外授权：owner 与管理员始终可访问该项目'),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /刷新授权列表/ }));
    expect(await screen.findByText('加载授权列表失败')).toBeInTheDocument();
  });

  it('授权 read 权限标签、撤销通用失败与新增授权校验/失败提示', async () => {
    aclMock.mockResolvedValue({
      items: [{ id: 'acl1', grantee_type: 'user', grantee_id: 'u2', perm: 'read', expires_at: '' }],
    });
    aclRevokeMock.mockRejectedValueOnce({ response: { data: { detail: '' } } });
    aclGrantMock.mockRejectedValue(new Error());
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));

    await user.click(screen.getByRole('button', { name: /加载授权列表/ }));
    expect(await screen.findByText('read')).toBeInTheDocument();
    expect(screen.getByText('长期有效')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /撤\s*销/ }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('撤销授权失败')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /新增授权/ }));
    const dialogs = screen.getAllByRole('dialog');
    const grantDialog = dialogs[dialogs.length - 1];

    await user.click(within(grantDialog).getByRole('button', { name: /授\s*权/ }));
    expect(await screen.findByText('请选择或填写被授权方')).toBeInTheDocument();
    expect(aclGrantMock).not.toHaveBeenCalled();

    await user.type(within(grantDialog).getByPlaceholderText('目标用户 ID'), 'u9');
    await user.click(within(grantDialog).getByRole('button', { name: /授\s*权/ }));
    expect(await screen.findByText('添加授权失败')).toBeInTheDocument();
  });

  it('管理员新增授权可切换角色下拉并携带过期时间提交', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    userListMock.mockResolvedValue({
      items: [
        { id: 'u2', username: 'bob', nickname: '鲍勃', role: 'user', status: 'active' },
        { id: 'u3', username: 'off', nickname: '', role: 'user', status: 'disabled' },
        { id: 'u6', username: 'carol', nickname: '', role: 'user', status: 'active' },
      ],
      total: 3,
      page: 1,
      page_size: 100,
    });
    rolesMock.mockResolvedValue({
      items: [
        { name: 'reviewer', label: '评审员', permissions: [], builtin: false },
        { name: 'auditor', label: '', permissions: [], builtin: true },
      ],
      assignable: ['reviewer', 'auditor'],
    });
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    await user.click(screen.getByRole('button', { name: /新增授权/ }));

    const dialogs = screen.getAllByRole('dialog');
    const grantDialog = dialogs[dialogs.length - 1];
    // 管理员可下拉选择启用用户；昵称缺失时用用户名兜底
    expect(await within(grantDialog).findByText('选择用户')).toBeInTheDocument();
    await user.click(within(grantDialog).getAllByRole('combobox')[1]);
    expect(await screen.findByText('carol（carol）')).toBeInTheDocument();
    await user.keyboard('{Escape}');

    await user.click(within(grantDialog).getAllByRole('combobox')[0]);
    await user.click(await screen.findByText('角色'));
    expect(await within(grantDialog).findByText('选择角色')).toBeInTheDocument();

    await user.click(within(grantDialog).getAllByRole('combobox')[1]);
    // 角色显示名缺失时用角色标识兜底
    expect(await screen.findByText('auditor（auditor）')).toBeInTheDocument();
    await user.click(await screen.findByText('评审员（reviewer）'));

    // 弹窗里有两个 datetime-local：第 0 个是生效时间，第 1 个才是过期时间
    const dateInputs = grantDialog.querySelectorAll('input[type="datetime-local"]');
    fireEvent.change(dateInputs[1], { target: { value: '2027-01-01T10:00' } });
    // 生效时间晚于过期时间时就地提示，改回早于过期时间后提示消失
    fireEvent.change(dateInputs[0], { target: { value: '2027-02-01T10:00' } });
    expect(await within(grantDialog).findByText(/生效时间必须早于过期时间/)).toBeInTheDocument();
    fireEvent.change(dateInputs[0], { target: { value: '2026-12-20T10:00' } });
    await waitFor(() =>
      expect(within(grantDialog).queryByText(/生效时间必须早于过期时间/)).not.toBeInTheDocument(),
    );
    await user.click(within(grantDialog).getByRole('button', { name: /授\s*权/ }));

    await waitFor(() =>
      expect(aclGrantMock).toHaveBeenCalledWith('p1', {
        grantee_type: 'role',
        grantee_id: 'reviewer',
        perm: 'read',
        expires_at: new Date('2027-01-01T10:00').toISOString(),
        not_before: new Date('2026-12-20T10:00').toISOString(),
        actions: null,
      }),
    );
    expect(await screen.findByText('授权已添加')).toBeInTheDocument();
  });

  it('管理员新增授权时用户与角色列表为空则回退手填并提示', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    userListMock.mockResolvedValue({});
    rolesMock.mockResolvedValue({});
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));
    await user.click(screen.getByRole('button', { name: /新增授权/ }));

    const dialogs = screen.getAllByRole('dialog');
    const grantDialog = dialogs[dialogs.length - 1];
    expect(await within(grantDialog).findByPlaceholderText('目标用户 ID')).toBeInTheDocument();
    expect(within(grantDialog).getByText(/非管理员无法列出全部用户\/角色/)).toBeInTheDocument();

    await user.click(within(grantDialog).getAllByRole('combobox')[0]);
    await user.click(await screen.findByText('角色'));
    expect(
      await within(grantDialog).findByPlaceholderText('角色标识，如 reviewer'),
    ).toBeInTheDocument();
    expect(within(grantDialog).getByText(/非管理员无法列出全部用户\/角色/)).toBeInTheDocument();
  });

  it('管理员转交时用户列表为空则回退手填输入框', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    userListMock.mockResolvedValueOnce({});
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));

    await user.click(screen.getByRole('button', { name: /转\s*交/ }));
    expect(await screen.findByPlaceholderText('填写目标用户 ID')).toBeInTheDocument();
    expect(screen.getByText(/非管理员无法列出全部用户/)).toBeInTheDocument();
    localStorage.clear();
  });

  it('管理员转交：昵称缺失用用户名，通用失败提示', async () => {
    localStorage.setItem('iacp_user', JSON.stringify({ username: 'root', role: 'admin' }));
    userListMock.mockResolvedValueOnce({
      items: [{ id: 'u5', username: 'bob', nickname: '', role: 'user', status: 'active' }],
      total: 1,
      page: 1,
      page_size: 100,
    });
    transferMock.mockRejectedValueOnce(new Error());
    const user = userEvent.setup();
    renderProjects();
    const row = await rowOf('演示项目');
    await user.click(within(row).getByRole('button', { name: /详情/ }));

    await user.click(screen.getByRole('button', { name: /转\s*交/ }));
    await user.click(await screen.findByRole('combobox'));
    await user.click(await screen.findByText('bob（bob）'));
    await user.click(screen.getByRole('button', { name: /确认转交/ }));

    await waitFor(() => expect(transferMock).toHaveBeenCalledWith('p1', 'u5'));
    expect(await screen.findByText('转交失败')).toBeInTheDocument();
    localStorage.clear();
  });

  it('放弃分片上传：无会话直接取消，服务端清理失败仅提示', async () => {
    chunkedUploadMock.mockImplementation(
      (
        file: File,
        opts: {
          signal?: AbortSignal;
          onProgress?: (r: number, t: number) => void;
          onSession?: (id: string) => void;
        },
      ) => {
        if (file.name === 'with-session.zip') opts.onSession?.('sess-2');
        opts.onProgress?.(1, 3);
        return new Promise((_resolve, reject) => {
          opts.signal?.addEventListener('abort', () => {
            const err = new Error('aborted');
            err.name = 'AbortError';
            reject(err);
          });
        });
      },
    );
    uploadAbortMock.mockRejectedValueOnce(new Error('boom'));
    const user = userEvent.setup();
    const { container } = renderProjects();
    await screen.findByText('演示项目');

    fireEvent.change(container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement, {
      target: { files: [makeFile('no-session.zip', 21 * 1024 * 1024)] },
    });
    await screen.findByText(/已选择/);
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    await user.click(await screen.findByRole('button', { name: /放弃并清理/ }));
    expect(await screen.findByText('已放弃本次上传并清理服务端分片')).toBeInTheDocument();
    expect(uploadAbortMock).not.toHaveBeenCalled();

    fireEvent.change(container.querySelectorAll('input[type="file"]')[0] as HTMLInputElement, {
      target: { files: [makeFile('with-session.zip', 21 * 1024 * 1024)] },
    });
    await screen.findByText(/已选择/);
    await user.click(screen.getByRole('button', { name: /确认上传/ }));
    await user.click(await screen.findByRole('button', { name: /放弃并清理/ }));
    await waitFor(() => expect(uploadAbortMock).toHaveBeenCalledWith('sess-2'));
    expect(
      await screen.findByText('服务端分片清理失败，会话将在过期后自动回收'),
    ).toBeInTheDocument();
  });
});
