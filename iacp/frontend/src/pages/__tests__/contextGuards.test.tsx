import { render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useKnowledge } from '../knowledge/context';
import { useProjects } from '../projects/context';

function KnowledgeProbe() {
  useKnowledge();
  return null;
}

function ProjectsProbe() {
  useProjects();
  return null;
}

describe('页面 Context 守卫', () => {
  let errorSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    // React 会把渲染期异常同时打到 console.error，这里静音以免污染测试输出
    errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  afterEach(() => {
    errorSpy.mockRestore();
  });

  it('useKnowledge 在 Provider 外使用时直接抛出可读错误', () => {
    expect(() => render(<KnowledgeProbe />)).toThrow(
      'useKnowledge 必须在 <KnowledgeProvider> 内使用',
    );
  });

  it('useProjects 在 Provider 外使用时直接抛出可读错误', () => {
    expect(() => render(<ProjectsProbe />)).toThrow('useProjects 必须在 <ProjectsProvider> 内使用');
  });
});
