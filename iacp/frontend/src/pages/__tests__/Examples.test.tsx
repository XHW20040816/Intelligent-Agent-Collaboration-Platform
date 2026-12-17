import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { App as AntApp } from 'antd';
import Examples from '../Examples';

// 该页是静态示例库：不请求后端，只验证搜索/切页/展开/复制四条交互与解析结果渲染。
function renderExamples() {
  return render(
    <AntApp>
      <Examples />
    </AntApp>,
  );
}

/** "共 N / 8 个示例" 由多个文本节点拼成，按 textContent 精确匹配。 */
function countLabel(text: string) {
  return screen.getByText((_, el) => el?.tagName === 'SPAN' && el.textContent?.trim() === text);
}

function cardOf(scenario: string): HTMLElement {
  const card = screen.getByText(scenario).closest('.ant-card');
  if (!card) throw new Error(`未找到场景卡片：${scenario}`);
  return card as HTMLElement;
}

const writeText = vi.fn();

describe('意图示例页', () => {
  beforeEach(() => {
    writeText.mockReset();
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
  });

  it('默认展示全部示例并渲染用户输入与场景说明', () => {
    renderExamples();

    expect(countLabel('共 8 / 8 个示例')).toBeInTheDocument();
    expect(screen.getAllByText('代码生成')[0]).toBeInTheDocument();
    expect(screen.getAllByText('用户输入')).toHaveLength(8);
    expect(screen.getByText('Web 后端 API')).toBeInTheDocument();
    expect(screen.getByText('从零实现完整功能')).toBeInTheDocument();
  });

  it('按关键词过滤示例并在无命中时给出空状态', () => {
    renderExamples();
    const input = screen.getByPlaceholderText('搜索示例...（输入关键词、技术栈或场景）');

    fireEvent.change(input, { target: { value: 'SQL 注入' } });
    expect(countLabel('共 1 / 8 个示例')).toBeInTheDocument();
    expect(screen.getByText('安全与性能审查')).toBeInTheDocument();
    expect(screen.queryByText('Web 后端 API')).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: '不存在的关键词' } });
    expect(screen.getByText('未找到匹配的示例，请尝试其他关键词')).toBeInTheDocument();
  });

  it('搜索类别标识也能命中（type 字段参与匹配）', () => {
    renderExamples();

    fireEvent.change(screen.getByPlaceholderText(/搜索示例/), {
      target: { value: 'test_generation' },
    });

    expect(countLabel('共 1 / 8 个示例')).toBeInTheDocument();
    expect(screen.getByText('单元测试覆盖')).toBeInTheDocument();
  });

  it('清空搜索后恢复全部示例', () => {
    renderExamples();

    fireEvent.change(screen.getByPlaceholderText(/搜索示例/), {
      target: { value: '安全与性能审查' },
    });
    expect(countLabel('共 1 / 8 个示例')).toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText(/搜索示例/), { target: { value: '' } });
    expect(countLabel('共 8 / 8 个示例')).toBeInTheDocument();
  });

  it('展开解析结果后展示目标描述、需求与子任务依赖', () => {
    renderExamples();

    fireEvent.click(screen.getAllByText('查看解析结果')[0]);

    expect(screen.getByText(/基于 FastAPI 的用户管理模块/)).toBeInTheDocument();
    expect(screen.getByText('POST /register — 用户注册，密码 bcrypt 哈希')).toBeInTheDocument();
    expect(
      screen.getByText(
        (_, el) => el?.tagName === 'SPAN' && el.textContent?.trim() === '子任务拆分（共 5 个）',
      ),
    ).toBeInTheDocument();
    // 代码生成示例里节点 2、3 都依赖节点 1
    expect(screen.getAllByText('前置: 1')).toHaveLength(2);
    expect(screen.getByText('前置: 2, 3, 4')).toBeInTheDocument();
  });

  it('解析结果展示语义上下文与非功能约束', () => {
    renderExamples();

    fireEvent.click(screen.getAllByText('查看解析结果')[0]);

    expect(screen.getByText('语义上下文')).toBeInTheDocument();
    expect(screen.getByText('web_backend')).toBeInTheDocument();
    expect(screen.getByText('JWT: JSON Web Token 无状态身份认证')).toBeInTheDocument();
    expect(screen.getByText('JWT 过期时间 30 分钟')).toBeInTheDocument();
  });

  it('术语为空时只渲染领域与非功能约束', () => {
    renderExamples();

    // 第 8 个示例（智能推断）没有术语表
    fireEvent.click(screen.getAllByText('查看解析结果')[7]);

    expect(screen.getByText('software_development')).toBeInTheDocument();
    expect(screen.queryByText('术语解释：')).not.toBeInTheDocument();
    expect(screen.getByText('需要用户进一步澄清技术栈和认证方式')).toBeInTheDocument();
  });

  it('点击复制输入把示例文本写入剪贴板', () => {
    renderExamples();

    fireEvent.click(within(cardOf('Web 后端 API')).getByRole('button', { name: /复制输入/ }));

    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText.mock.calls[0][0]).toContain('帮我用 FastAPI 写一个用户管理模块');
  });

  it('切换到快速上手展示步骤说明与类型字典', () => {
    renderExamples();

    fireEvent.click(screen.getByText('快速上手'));

    expect(screen.getByText('如何使用 IACP 平台？')).toBeInTheDocument();
    expect(screen.getByText('第 1 步：输入意图')).toBeInTheDocument();
    expect(screen.getByText('意图类型说明')).toBeInTheDocument();
    expect(screen.getByText('智能体类型说明')).toBeInTheDocument();
    expect(screen.getByText('生成单元测试代码，确保覆盖率和质量')).toBeInTheDocument();
    expect(screen.getByText('审查智能体')).toBeInTheDocument();
  });
});
