import { useEffect } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import { MemoryRouter } from 'react-router-dom';
import IdeEditor from '../IdeEditor';
import { I18nProvider } from '../../i18n';

const listMock = vi.fn();
const getMock = vi.fn();
const treeMock = vi.fn();
const readFileMock = vi.fn();
const writeFileMock = vi.fn();
const downloadFileMock = vi.fn();

const monacoState = vi.hoisted(() => ({
  action: null as null | { run: () => void },
}));

interface MockEditorProps {
  value?: string;
  language?: string;
  onChange?: (value: string | undefined) => void;
  onMount?: (editor: { addAction: (action: { run: () => void }) => void }) => void;
}

function MockEditor({ value, language, onChange, onMount }: MockEditorProps) {
  useEffect(() => {
    onMount?.({
      addAction: (action) => {
        monacoState.action = action;
      },
    });
    // 仅模拟挂载一次；测试中入参不会变化
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <textarea
      data-testid="monaco"
      data-language={language}
      value={value ?? ''}
      onChange={(e) => onChange?.(e.target.value === '' ? undefined : e.target.value)}
    />
  );
}

vi.mock('@monaco-editor/react', () => ({ default: MockEditor }));
vi.mock('../../monacoSetup', () => ({}));

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    projectApi: {
      ...actual.projectApi,
      list: (...args: unknown[]) => listMock(...args),
      get: (...args: unknown[]) => getMock(...args),
      tree: (...args: unknown[]) => treeMock(...args),
      readFile: (...args: unknown[]) => readFileMock(...args),
      writeFile: (...args: unknown[]) => writeFileMock(...args),
      downloadFile: (...args: unknown[]) => downloadFileMock(...args),
    },
  };
});

const TREE = {
  tree: [
    {
      name: 'src',
      type: 'folder',
      children: [
        { name: 'main.py', type: 'file' },
        { name: 'logo.png', type: 'file' },
      ],
    },
    { name: 'README', type: 'file' },
    { name: 'empty.txt', type: 'file' },
    { name: 'trailing.', type: 'file' },
  ],
};

function renderIde(initialEntry = '/ide?project=p1') {
  return render(
    <I18nProvider>
      <AntApp>
        <MemoryRouter initialEntries={[initialEntry]}>
          <IdeEditor />
        </MemoryRouter>
      </AntApp>
    </I18nProvider>,
  );
}

describe('项目 IDE 页', () => {
  beforeEach(() => {
    listMock.mockReset();
    getMock.mockReset();
    treeMock.mockReset();
    readFileMock.mockReset();
    writeFileMock.mockReset();
    downloadFileMock.mockReset();
    monacoState.action = null;
    listMock.mockResolvedValue([
      { id: 'p1', name: '项目A', file_count: 2 },
      { id: 'p2', name: '项目B', file_count: 1 },
    ]);
    getMock.mockImplementation((id: string) =>
      Promise.resolve({ id, name: id === 'p2' ? '项目B' : '项目A' }),
    );
    treeMock.mockResolvedValue(TREE);
    readFileMock.mockImplementation((_pid: string, path: string) => {
      if (path.endsWith('.png')) {
        return Promise.resolve({ binary: true, download_url: '/dl/logo.png', size: 100 });
      }
      if (path === 'empty.txt') return Promise.resolve({});
      return Promise.resolve({ content: `content of ${path}` });
    });
    writeFileMock.mockResolvedValue(undefined);
    downloadFileMock.mockResolvedValue(new Blob(['x']));
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(() => 'blob:mock'),
    });
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(),
    });
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  });

  it('未指定项目时提示先选择项目，并可从下拉框选择', async () => {
    const user = userEvent.setup();
    renderIde('/ide');
    expect(await screen.findByText('请先选择项目')).toBeInTheDocument();
    expect(screen.getByText('选择项目后，点击文件树中的文件查看内容')).toBeInTheDocument();
    await user.click(screen.getByRole('combobox'));
    await user.click(await screen.findByText(/项目A.*2 文件/));
    await waitFor(() => expect(getMock).toHaveBeenCalledWith('p1'));
    expect(await screen.findByText('main.py')).toBeInTheDocument();
  });

  it('带项目参数时加载项目与文件树并按文件夹展开', async () => {
    renderIde();
    expect(await screen.findByText('main.py')).toBeInTheDocument();
    expect(screen.getByText('README')).toBeInTheDocument();
    expect(getMock).toHaveBeenCalledWith('p1');
    expect(treeMock).toHaveBeenCalledWith('p1');
    expect(screen.getByText('项目A')).toBeInTheDocument();
  });

  it('项目列表加载失败时保持可用', async () => {
    listMock.mockRejectedValue(new Error('boom'));
    renderIde('/ide');
    expect(await screen.findByText('请先选择项目')).toBeInTheDocument();
  });

  it('加载项目失败时提示错误', async () => {
    getMock.mockRejectedValue(new Error('boom'));
    renderIde();
    expect(await screen.findByText('加载项目失败')).toBeInTheDocument();
  });

  it('选择嵌套文件后展示内容、支持编辑并保存', async () => {
    const user = userEvent.setup();
    renderIde();
    await user.click(await screen.findByText('main.py'));
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe('content of src/main.py'));
    expect(editor.getAttribute('data-language')).toBe('python');
    expect(screen.getByRole('button', { name: /已保存/ })).toBeDisabled();

    await user.type(editor, '!');
    expect(await screen.findByRole('button', { name: /保存 \(Ctrl\+S\)/ })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /保存 \(Ctrl\+S\)/ }));
    await waitFor(() =>
      expect(writeFileMock).toHaveBeenCalledWith('p1', 'src/main.py', 'content of src/main.py!'),
    );
    expect(await screen.findByText('保存成功')).toBeInTheDocument();
    expect(await screen.findByRole('button', { name: /已保存/ })).toBeInTheDocument();
  });

  it('保存失败时提示', async () => {
    const user = userEvent.setup();
    writeFileMock.mockRejectedValueOnce(new Error('boom'));
    renderIde();
    await user.click(await screen.findByText('README'));
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe('content of README'));
    expect(editor.getAttribute('data-language')).toBe('plaintext');
    await user.type(editor, 'x');
    await user.click(screen.getByRole('button', { name: /保存 \(Ctrl\+S\)/ }));
    expect(await screen.findByText('保存失败')).toBeInTheDocument();
    expect(writeFileMock).toHaveBeenCalledWith('p1', 'README', 'content of READMEx');
  });

  it('Ctrl+S 快捷键可触发保存，无修改时提示', async () => {
    const user = userEvent.setup();
    renderIde();
    await user.click(await screen.findByText('README'));
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe('content of README'));
    await user.type(editor, 'x');
    expect(monacoState.action).not.toBeNull();
    await act(async () => {
      monacoState.action?.run();
    });
    expect(writeFileMock).toHaveBeenCalledTimes(1);
    expect(await screen.findByText('保存成功')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: /已保存/ })).toBeDisabled());
    await act(async () => {
      monacoState.action?.run();
    });
    expect(await screen.findByText('当前没有未保存内容')).toBeInTheDocument();
  });

  it('保存过程中再次触发快捷键会被忽略', async () => {
    const user = userEvent.setup();
    let resolveWrite: (v?: unknown) => void = () => {};
    writeFileMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveWrite = resolve;
        }),
    );
    renderIde();
    await user.click(await screen.findByText('README'));
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe('content of README'));
    await user.type(editor, 'x');
    await act(async () => {
      monacoState.action?.run();
    });
    await waitFor(() => expect(writeFileMock).toHaveBeenCalledTimes(1));
    await act(async () => {
      monacoState.action?.run();
    });
    expect(writeFileMock).toHaveBeenCalledTimes(1);
    await act(async () => {
      resolveWrite();
    });
  });

  it('存在未保存修改时禁止切换文件', async () => {
    const user = userEvent.setup();
    renderIde();
    await user.click(await screen.findByText('main.py'));
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe('content of src/main.py'));
    await user.type(editor, '!');
    await user.click(screen.getByText('README'));
    expect(await screen.findByText('当前文件有未保存修改，请先保存后再切换')).toBeInTheDocument();
    expect((screen.getByTestId('monaco') as HTMLTextAreaElement).value).toBe(
      'content of src/main.py!',
    );
  });

  it('存在未保存修改时禁止切换项目，保存后可切换并搜索', async () => {
    const user = userEvent.setup();
    renderIde();
    await user.click(await screen.findByText('main.py'));
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe('content of src/main.py'));
    await user.type(editor, '!');
    await user.click(screen.getByRole('combobox'));
    await user.click(await screen.findByText(/项目B.*1 文件/));
    expect(
      await screen.findByText('当前文件有未保存修改，请先保存后再切换项目'),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /保存 \(Ctrl\+S\)/ }));
    await waitFor(() => expect(writeFileMock).toHaveBeenCalled());

    await user.click(screen.getByRole('combobox'));
    await user.type(screen.getByRole('combobox'), 'B');
    const dropdown = document.querySelector('.ant-select-dropdown') as HTMLElement;
    expect(within(dropdown).queryByText(/项目A/)).not.toBeInTheDocument();
    await user.click(await screen.findByText(/项目B.*1 文件/));
    await waitFor(() => expect(getMock).toHaveBeenCalledWith('p2'));
    expect(await screen.findByText('项目B')).toBeInTheDocument();
    expect(screen.getByText('选择项目后，点击文件树中的文件查看内容')).toBeInTheDocument();
  });

  it('二进制文件提供下载，下载失败时提示', async () => {
    const user = userEvent.setup();
    renderIde();
    await user.click(await screen.findByText('logo.png'));
    expect(await screen.findByText('二进制文件不支持在线预览')).toBeInTheDocument();
    expect(screen.getByText('100 字节')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '下载文件' }));
    await waitFor(() => expect(downloadFileMock).toHaveBeenCalledWith('p1', 'src/logo.png'));
    expect(URL.createObjectURL).toHaveBeenCalled();

    downloadFileMock.mockRejectedValueOnce(new Error('boom'));
    await user.click(screen.getByRole('button', { name: '下载文件' }));
    expect(await screen.findByText('下载失败')).toBeInTheDocument();
  });

  it('读取文件失败时提示', async () => {
    const user = userEvent.setup();
    readFileMock.mockRejectedValueOnce(new Error('boom'));
    renderIde();
    await user.click(await screen.findByText('main.py'));
    expect(await screen.findByText('读取文件失败')).toBeInTheDocument();
  });

  it('文本内容为空时编辑器内容为空字符串', async () => {
    const user = userEvent.setup();
    renderIde();
    await user.click(await screen.findByText('empty.txt'));
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe(''));
    expect(editor.getAttribute('data-language')).toBe('plaintext');

    // 清空编辑内容时 Monaco 可能回传 undefined，等同于空字符串
    await user.type(editor, 'abc');
    expect(editor.value).toBe('abc');
    await user.clear(editor);
    expect(editor.value).toBe('');
    expect(await screen.findByRole('button', { name: /保存 \(Ctrl\+S\)/ })).toBeInTheDocument();
  });

  it('文件名无扩展名片段时按纯文本处理', async () => {
    const user = userEvent.setup();
    renderIde();
    await user.click(await screen.findByText('trailing.'));
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe('content of trailing.'));
    expect(editor.getAttribute('data-language')).toBe('plaintext');
  });

  it('项目文件树为空时仍可展示项目信息', async () => {
    treeMock.mockResolvedValueOnce({});
    renderIde();
    expect(await screen.findByText('项目A')).toBeInTheDocument();
    expect(screen.queryByText('main.py')).not.toBeInTheDocument();
  });

  it('快速切换文件时丢弃过期的成功响应', async () => {
    const user = userEvent.setup();
    const deferred: Record<
      string,
      { resolve: (v: unknown) => void; reject: (e: unknown) => void }
    > = {};
    readFileMock.mockImplementation(
      (_pid: string, path: string) =>
        new Promise((resolve, reject) => {
          deferred[path] = { resolve, reject };
        }),
    );
    renderIde();
    await user.click(await screen.findByText('main.py'));
    await user.click(await screen.findByText('README'));
    await act(async () => {
      deferred['README'].resolve({ content: 'readme content' });
    });
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe('readme content'));
    await act(async () => {
      deferred['src/main.py'].resolve({ content: 'stale content' });
    });
    expect(editor.value).toBe('readme content');
  });

  it('快速切换文件时丢弃过期的失败响应', async () => {
    const user = userEvent.setup();
    const deferred: Record<
      string,
      { resolve: (v: unknown) => void; reject: (e: unknown) => void }
    > = {};
    readFileMock.mockImplementation(
      (_pid: string, path: string) =>
        new Promise((resolve, reject) => {
          deferred[path] = { resolve, reject };
        }),
    );
    renderIde();
    await user.click(await screen.findByText('main.py'));
    await user.click(await screen.findByText('README'));
    await act(async () => {
      deferred['README'].resolve({ content: 'readme content' });
    });
    await waitFor(() =>
      expect((screen.getByTestId('monaco') as HTMLTextAreaElement).value).toBe('readme content'),
    );
    await act(async () => {
      deferred['src/main.py'].reject(new Error('boom'));
    });
    expect(screen.queryByText('读取文件失败')).not.toBeInTheDocument();
  });

  it('拖拽分隔条调整侧栏宽度并夹在 200-600 之间', async () => {
    const { container } = renderIde();
    await screen.findByText('main.py');
    const sidebar = container.querySelector('div[style*="320px"]') as HTMLElement;
    const divider = container.querySelector('div[style*="col-resize"]') as HTMLElement;
    expect(divider).toBeTruthy();
    expect(sidebar.style.width).toBe('320px');
    fireEvent.mouseDown(divider, { clientX: 100 });
    fireEvent.mouseMove(document, { clientX: 900 });
    expect(sidebar.style.width).toBe('600px');
    fireEvent.mouseMove(document, { clientX: -1000 });
    expect(sidebar.style.width).toBe('200px');
    fireEvent.mouseUp(document);
    fireEvent.mouseMove(document, { clientX: 50 });
    expect(sidebar.style.width).toBe('200px');
  });

  it('可折叠与展开文件树', async () => {
    const user = userEvent.setup();
    const { container } = renderIde();
    await screen.findByText('main.py');
    const switcher = container.querySelector('.ant-tree-switcher') as HTMLElement;
    await user.click(switcher);
    await waitFor(() => expect(screen.queryByText('main.py')).not.toBeInTheDocument());
    await user.click(switcher);
    expect(await screen.findByText('main.py')).toBeInTheDocument();
  });

  it('再次点击已选文件会被忽略', async () => {
    const user = userEvent.setup();
    renderIde();
    const node = await screen.findByText('README');
    await user.click(node);
    const editor = (await screen.findByTestId('monaco')) as HTMLTextAreaElement;
    await waitFor(() => expect(editor.value).toBe('content of README'));
    await user.click(screen.getByText('README'));
    expect(readFileMock).toHaveBeenCalledTimes(1);
  });

  it('详情头部隐藏保存按钮（二进制文件）', async () => {
    const user = userEvent.setup();
    renderIde();
    await user.click(await screen.findByText('logo.png'));
    await screen.findByText('二进制文件不支持在线预览');
    const header = screen.getByText('IDE').closest('div')?.parentElement as HTMLElement;
    expect(within(header).queryByRole('button', { name: /保存/ })).not.toBeInTheDocument();
  });
});
