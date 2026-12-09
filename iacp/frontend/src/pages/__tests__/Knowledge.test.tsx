import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { App as AntApp } from 'antd';
import Knowledge from '../Knowledge';
import { I18nProvider } from '../../i18n';

const statsMock = vi.fn();
const docsMock = vi.fn();
const articlesMock = vi.fn();
const ontologyMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    knowledgeApi: {
      stats: (...a: unknown[]) => statsMock(...a),
      documents: (...a: unknown[]) => docsMock(...a),
      articles: (...a: unknown[]) => articlesMock(...a),
      ontology: (...a: unknown[]) => ontologyMock(...a),
      search: vi.fn(),
      query: vi.fn(),
    },
  };
});

function renderKnowledge() {
  return render(
    <I18nProvider>
      <AntApp>
        <Knowledge />
      </AntApp>
    </I18nProvider>,
  );
}

describe('知识库页', () => {
  beforeEach(() => {
    statsMock.mockReset();
    docsMock.mockReset();
    articlesMock.mockReset();
    ontologyMock.mockReset();
    statsMock.mockResolvedValue({
      total_documents: 3,
      collection_name: 'iacp_knowledge',
      persist_dir: '/tmp',
    });
    docsMock.mockResolvedValue({ items: [], total: 0 });
    articlesMock.mockResolvedValue({ items: [], total: 0 });
    ontologyMock.mockResolvedValue({ concepts: [] });
  });

  it('渲染四层知识视图与统计数字', async () => {
    renderKnowledge();
    expect(await screen.findByText(/浏览证据/)).toBeInTheDocument();
    expect(await screen.findByText(/知识库 \(LLMWiki\)/)).toBeInTheDocument();
    expect(await screen.findByText(/业务本体 \(Ontology\)/)).toBeInTheDocument();
    expect(statsMock).toHaveBeenCalled();
  });
});
