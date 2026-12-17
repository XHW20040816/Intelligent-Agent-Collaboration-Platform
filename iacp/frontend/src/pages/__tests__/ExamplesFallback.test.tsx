import { describe, expect, it } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { App as AntApp } from 'antd';
import Examples from '../Examples';
import type { ExampleIntent } from '../Examples';

// 内置的 8 条示例字段都很完整，渲染层里"未知意图类型 / 缺 semantic 子字段 /
// 未知智能体类型"这几条兜底分支一条都走不到。这里通过示例库注入口喂一条
// 字段残缺的示例，专门验证这些兜底分支而不是改内置数据。
const EDGE_CASE = {
  id: 'edge-1',
  type: 'custom_kind',
  label: '自定义示例',
  icon: '🧪',
  scenario: '边界场景',
  userInput: '帮我写点东西',
  description: '用于覆盖兜底渲染',
  suitableFor: '单元测试',
  tips: ['提示一'],
  output: {
    intent_type: 'code_generation',
    target_description: '边界目标',
    requirements: ['需求一'],
    constraints: { language: 'python' },
    subtasks: [
      { node_id: '1', agent_type: 'custom_agent', description: '自定义节点', dependencies: [] },
    ],
    confidence: 0.3,
    // 缺 terms / constraints 且 domain 为空：语义上下文整块不渲染
    semantic_context: { domain: '', confidence: 0.3 },
  },
} as unknown as ExampleIntent;

function renderWith(examples: ExampleIntent[]) {
  return render(
    <AntApp>
      <Examples examples={examples} />
    </AntApp>,
  );
}

/** “共 N / M 个示例”由多个文本节点拼成，按 textContent 精确匹配。 */
function countLabel(text: string) {
  return screen.getByText((_, el) => el?.tagName === 'SPAN' && el.textContent?.trim() === text);
}

describe('意图示例页兜底渲染', () => {
  it('未知意图类型回退为原始 type，示例数量按注入的条数统计', () => {
    renderWith([EDGE_CASE]);

    expect(countLabel('共 1 / 1 个示例')).toBeInTheDocument();
    // INTENT_TYPE_MAP 里没有 custom_kind：标签文字原样输出
    expect(screen.getByText('custom_kind')).toBeInTheDocument();
    expect(screen.getByText('自定义示例')).toBeInTheDocument();
  });

  it('语义上下文子字段缺省且领域为空时整块不渲染', () => {
    renderWith([EDGE_CASE]);

    fireEvent.click(screen.getByText('查看解析结果'));

    expect(screen.getByText('边界目标')).toBeInTheDocument();
    expect(screen.queryByText('语义上下文')).not.toBeInTheDocument();
    expect(screen.queryByText('术语解释：')).not.toBeInTheDocument();
    // 技术约束来自 output.constraints，与语义上下文无关，仍然展示
    expect(screen.getByText('language: python')).toBeInTheDocument();
  });

  it('未知智能体类型直接展示原始标识', () => {
    renderWith([EDGE_CASE]);

    fireEvent.click(screen.getByText('查看解析结果'));

    expect(screen.getByText('custom_agent')).toBeInTheDocument();
    expect(screen.getByText('自定义节点')).toBeInTheDocument();
  });

  it('注入空示例库时展示空状态而不是崩溃', () => {
    renderWith([]);

    expect(countLabel('共 0 / 0 个示例')).toBeInTheDocument();
    expect(screen.getByText('未找到匹配的示例，请尝试其他关键词')).toBeInTheDocument();
  });
});
