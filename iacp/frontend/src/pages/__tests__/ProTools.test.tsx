import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import ProTools from '../ProTools';

const draftPlanMock = vi.fn();
const generateDocumentMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    proApi: {
      draftPlan: (...a: unknown[]) => draftPlanMock(...a),
      generateDocument: (...a: unknown[]) => generateDocumentMock(...a),
    },
  };
});

function renderPage() {
  return render(
    <AntApp>
      <ProTools />
    </AntApp>,
  );
}

describe('Pro 工具页', () => {
  beforeEach(() => {
    draftPlanMock.mockReset();
    generateDocumentMock.mockReset();
    draftPlanMock.mockResolvedValue({ plan: 'x', rounds: 3 });
    generateDocumentMock.mockResolvedValue({ content: 'doc', filename: 'api-design.md' });
  });

  it('提交规划草稿并展示结构化结果', async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText('规划主题'), '设计评论模块');
    await user.type(screen.getByLabelText('补充上下文'), '使用 React + FastAPI');
    await user.click(screen.getByRole('button', { name: /生成规划草稿/ }));

    await waitFor(() =>
      expect(draftPlanMock).toHaveBeenCalledWith('设计评论模块', '使用 React + FastAPI', 3),
    );
    expect(await screen.findByText(/"plan": "x"/)).toBeInTheDocument();
    expect(await screen.findByText('规划草稿已生成')).toBeInTheDocument();
  });

  it('规划主题为空时拦截提交', async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole('button', { name: /生成规划草稿/ }));
    expect(await screen.findByText('请输入规划主题')).toBeInTheDocument();
    expect(draftPlanMock).not.toHaveBeenCalled();
  });

  it('提交文档生成并可携带文件名', async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText('文档需求'), '编写接口说明');
    await user.type(screen.getByLabelText('文件名（可选）'), 'api-design.md');
    await user.click(screen.getByRole('button', { name: /生成文档草稿/ }));

    await waitFor(() =>
      expect(generateDocumentMock).toHaveBeenCalledWith('编写接口说明', '', 'api-design.md'),
    );
    expect(await screen.findByText(/"content": "doc"/)).toBeInTheDocument();
    expect(await screen.findByText('文档草稿已生成')).toBeInTheDocument();
  });

  it('草稿结果支持复制与下载', async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    const createObjectURL = vi.fn(() => 'blob:mock');
    const revokeObjectURL = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, configurable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectURL, configurable: true });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});

    renderPage();
    await user.type(screen.getByLabelText('规划主题'), '设计评论模块');
    await user.click(screen.getByRole('button', { name: /生成规划草稿/ }));
    await screen.findByText(/"plan": "x"/);

    await user.click(screen.getByRole('button', { name: /复制 JSON/ }));
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(expect.stringContaining('"plan": "x"')),
    );
    expect(await screen.findByText('草稿已复制到剪贴板')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /下载草稿/ }));
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:mock');
    clickSpy.mockRestore();
  });

  it('422 数组 detail 提取首条错误信息', async () => {
    generateDocumentMock.mockRejectedValue({
      response: {
        data: {
          detail: [
            { loc: ['body', 'description'], msg: 'String should have at least 2 characters' },
          ],
        },
      },
    });
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText('文档需求'), 'x');
    await user.click(screen.getByRole('button', { name: /生成文档草稿/ }));

    expect(
      await screen.findByText('description: String should have at least 2 characters'),
    ).toBeInTheDocument();
  });

  it('生成失败时展示后端 detail', async () => {
    generateDocumentMock.mockRejectedValue({ response: { data: { detail: '模型不可用' } } });
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText('文档需求'), '编写接口说明');
    await user.click(screen.getByRole('button', { name: /生成文档草稿/ }));

    expect(await screen.findByText('模型不可用')).toBeInTheDocument();
  });

  it('文档需求为空时拦截提交', async () => {
    const user = userEvent.setup();
    renderPage();

    await user.click(screen.getByRole('button', { name: /生成文档草稿/ }));
    expect(await screen.findByText('请输入文档需求')).toBeInTheDocument();
    expect(generateDocumentMock).not.toHaveBeenCalled();
  });

  it('规划失败时优先展示后端 detail，其次 message，最后兜底文案', async () => {
    draftPlanMock.mockRejectedValueOnce({ response: { data: { detail: '配额已用尽' } } });
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText('规划主题'), '设计评论模块');
    await user.click(screen.getByRole('button', { name: /生成规划草稿/ }));
    expect(await screen.findByText('配额已用尽')).toBeInTheDocument();

    draftPlanMock.mockRejectedValueOnce(new Error('连接超时'));
    await user.click(screen.getByRole('button', { name: /生成规划草稿/ }));
    expect(await screen.findByText('连接超时')).toBeInTheDocument();

    draftPlanMock.mockRejectedValueOnce({});
    await user.click(screen.getByRole('button', { name: /生成规划草稿/ }));
    expect(await screen.findByText('规划草稿生成失败（模型可能未配置）')).toBeInTheDocument();
  });

  it('文档失败且无任何错误信息时回退到兜底文案', async () => {
    generateDocumentMock.mockRejectedValue({});
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText('文档需求'), '编写接口说明');
    await user.click(screen.getByRole('button', { name: /生成文档草稿/ }));

    expect(await screen.findByText('文档生成失败（模型可能未配置）')).toBeInTheDocument();
  });

  it('422 数组 detail 缺少字段定位时只展示 msg', async () => {
    generateDocumentMock.mockRejectedValue({
      response: { data: { detail: [{ msg: 'Too short' }] } },
    });
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText('文档需求'), 'x');
    await user.click(screen.getByRole('button', { name: /生成文档草稿/ }));

    expect(await screen.findByText('Too short')).toBeInTheDocument();
  });

  it('审查轮数留空时按默认 3 轮提交', async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText('规划主题'), '设计评论模块');
    await user.clear(screen.getByLabelText('审查轮数'));
    await user.click(screen.getByRole('button', { name: /生成规划草稿/ }));

    await waitFor(() => expect(draftPlanMock).toHaveBeenCalledWith('设计评论模块', '', 3));
  });

  it('复制失败时提示手动选择文本', async () => {
    const user = userEvent.setup();
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: vi.fn().mockRejectedValue(new Error('denied')) },
      configurable: true,
    });

    renderPage();
    await user.type(screen.getByLabelText('规划主题'), '设计评论模块');
    await user.click(screen.getByRole('button', { name: /生成规划草稿/ }));
    await screen.findByText(/"plan": "x"/);

    await user.click(screen.getByRole('button', { name: /复制 JSON/ }));
    expect(await screen.findByText('复制失败，请手动选择文本')).toBeInTheDocument();
  });
});
