import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { App as AntApp } from 'antd';
import Knowledge from '../Knowledge';
import { I18nProvider } from '../../i18n';

const statsMock = vi.fn();
const docsMock = vi.fn();
const articlesMock = vi.fn();
const ontologyMock = vi.fn();
const searchMock = vi.fn();
const queryMock = vi.fn();
const clearMock = vi.fn();
const organizeMock = vi.fn();
const articleDeleteMock = vi.fn();
const ontologyCreateMock = vi.fn();

vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    knowledgeApi: {
      stats: (...a: unknown[]) => statsMock(...a),
      documents: (...a: unknown[]) => docsMock(...a),
      articles: (...a: unknown[]) => articlesMock(...a),
      ontology: (...a: unknown[]) => ontologyMock(...a),
      search: (...a: unknown[]) => searchMock(...a),
      query: (...a: unknown[]) => queryMock(...a),
      clear: (...a: unknown[]) => clearMock(...a),
      organize: (...a: unknown[]) => organizeMock(...a),
      articleDelete: (...a: unknown[]) => articleDeleteMock(...a),
      ontologyCreate: (...a: unknown[]) => ontologyCreateMock(...a),
    },
  };
});

const EVIDENCE_ITEM = {
  id: 'd1234567890abc',
  document: '证据正文内容',
  metadata: {
    agent_type: 'CodeAgent',
    task_id: 'task1234567890',
    keys: 'code, tests',
    description: '这是一段很长的描述'.repeat(12),
    indexed_at: '2026-11-01T02:00:00Z',
  },
};

const ARTICLE_ITEM = {
  id: 'a1',
  title: 'JWT 认证经验',
  summary: '关于令牌认证的摘要',
  domain: 'api_design',
  tags: ['jwt', 'auth'],
  source_count: 3,
  created_at: '2026-11-02T03:04:05Z',
  content: '知识条目正文内容',
};

const CONCEPT_ITEM = {
  id: 'c1',
  name: 'JWT 认证',
  definition: '基于令牌的认证方式',
  domain: 'api_design',
  parent_id: 'p1234567890',
  synonyms: ['Token Auth', '令牌认证'],
};

function renderKnowledge() {
  return render(
    <I18nProvider>
      <AntApp>
        <Knowledge />
      </AntApp>
    </I18nProvider>,
  );
}

function asAdmin() {
  localStorage.setItem('iacp_user', JSON.stringify({ id: 'u1', role: 'admin' }));
}

describe('知识库页', () => {
  beforeEach(() => {
    statsMock.mockReset();
    docsMock.mockReset();
    articlesMock.mockReset();
    ontologyMock.mockReset();
    searchMock.mockReset();
    queryMock.mockReset();
    clearMock.mockReset();
    organizeMock.mockReset();
    articleDeleteMock.mockReset();
    ontologyCreateMock.mockReset();
    localStorage.clear();
    statsMock.mockResolvedValue({
      total_documents: 3,
      collection_name: 'iacp_knowledge',
      persist_dir: '/tmp',
    });
    docsMock.mockResolvedValue({ items: [], total: 0 });
    articlesMock.mockResolvedValue({ items: [], total: 0 });
    ontologyMock.mockResolvedValue({ concepts: [] });
    clearMock.mockResolvedValue({ deleted: 2 });
    organizeMock.mockResolvedValue({ created: 5 });
    articleDeleteMock.mockResolvedValue({});
    ontologyCreateMock.mockResolvedValue({});
  });

  it('渲染四层知识视图与统计数字', async () => {
    renderKnowledge();
    expect(await screen.findByText(/浏览证据/)).toBeInTheDocument();
    expect(await screen.findByText(/知识库 \(LLMWiki\)/)).toBeInTheDocument();
    expect(await screen.findByText(/业务本体 \(Ontology\)/)).toBeInTheDocument();
    expect(statsMock).toHaveBeenCalled();
  });

  it('证据列表渲染元数据、长描述截断与索引时间', async () => {
    docsMock.mockResolvedValue({
      items: [
        EVIDENCE_ITEM,
        { id: 'd2', document: '简短证据', metadata: { description: '短描述' } },
      ],
      total: 2,
    });
    renderKnowledge();

    expect(await screen.findByText('简短证据')).toBeInTheDocument();
    expect(screen.getAllByText('CodeAgent').length).toBeGreaterThan(0);
    expect(screen.getByText('短描述')).toBeInTheDocument();
    expect(screen.getByText(/任务: task1234/)).toBeInTheDocument();
    expect(screen.getByText(/产出字段: code, tests/)).toBeInTheDocument();
    expect(screen.getByText(/索引时间: 2026-11-01/)).toBeInTheDocument();
    expect(screen.getByText(/浏览证据 \(2\)/)).toBeInTheDocument();
  });

  it('加载中展示占位与统计横杠', async () => {
    statsMock.mockReturnValue(new Promise(() => {}));
    docsMock.mockReturnValue(new Promise(() => {}));
    articlesMock.mockReturnValue(new Promise(() => {}));
    ontologyMock.mockReturnValue(new Promise(() => {}));
    const { container } = renderKnowledge();

    expect(await screen.findByText(/浏览证据/)).toBeInTheDocument();
    expect(screen.getByText('-')).toBeInTheDocument();
    expect(container.querySelectorAll('.ant-spin').length).toBeGreaterThan(0);
  });

  it('各分区加载失败时分别提示', async () => {
    statsMock.mockRejectedValue(new Error('stats'));
    docsMock.mockRejectedValue(new Error('docs'));
    articlesMock.mockRejectedValue(new Error('articles'));
    ontologyMock.mockRejectedValue(new Error('ontology'));
    renderKnowledge();

    expect(await screen.findByText('获取知识库统计失败')).toBeInTheDocument();
    expect(await screen.findByText('获取证据列表失败')).toBeInTheDocument();
    expect(await screen.findByText('获取知识条目失败')).toBeInTheDocument();
    expect(await screen.findByText('获取业务本体失败')).toBeInTheDocument();
  });

  it('普通用户看不到管理员操作入口', async () => {
    articlesMock.mockResolvedValue({ items: [ARTICLE_ITEM], total: 1 });
    const user = userEvent.setup();
    renderKnowledge();

    expect(screen.queryByRole('button', { name: /清\s*空/ })).not.toBeInTheDocument();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    expect(await screen.findByText('JWT 认证经验')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /整理知识/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /删\s*除/ })).not.toBeInTheDocument();

    await user.click(screen.getByText(/业务本体 \(Ontology\) · 对齐业务/));
    expect(screen.queryByRole('button', { name: /添加概念/ })).not.toBeInTheDocument();
  });

  it('管理员可清空证据并刷新统计', async () => {
    asAdmin();
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByRole('button', { name: /清\s*空/ }));
    expect(await screen.findByText('确定要清空整个证据库吗？')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /确\s*认/ }));

    expect(await screen.findByText('已清空 2 条证据')).toBeInTheDocument();
    expect(clearMock).toHaveBeenCalled();
    expect(statsMock).toHaveBeenCalledTimes(2);
    expect(docsMock).toHaveBeenCalledTimes(2);
  });

  it('清空失败时提示错误', async () => {
    asAdmin();
    clearMock.mockRejectedValue(new Error('clear'));
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByRole('button', { name: /清\s*空/ }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('清空失败')).toBeInTheDocument();
  });

  it('刷新按钮重新拉取统计与证据', async () => {
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByRole('button', { name: '刷新' }));
    await waitFor(() => expect(statsMock).toHaveBeenCalledTimes(2));
    expect(docsMock).toHaveBeenCalledTimes(2);
  });

  it('语义检索展示结果并按相似度排序标签', async () => {
    searchMock.mockResolvedValue({
      results: [
        {
          document: '检索命中的证据',
          metadata: { agent_type: 'TestAgent' },
          score: 0.876,
        },
      ],
    });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('语义检索'));
    await user.type(screen.getByPlaceholderText(/语义检索证据/), '认证');
    await user.click(screen.getByRole('button', { name: /检\s*索/ }));

    expect(await screen.findByText('检索命中的证据')).toBeInTheDocument();
    expect(screen.getByText('相似度: 88%')).toBeInTheDocument();
    expect(searchMock).toHaveBeenCalledWith('认证');
  });

  it('检索为空输入时不发请求，失败时提示并清空结果', async () => {
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('语义检索'));
    expect(screen.getByText('输入查询词后开始语义检索')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /检\s*索/ }));
    expect(searchMock).not.toHaveBeenCalled();

    searchMock.mockRejectedValue(new Error('search'));
    await user.type(screen.getByPlaceholderText(/语义检索证据/), '不存在');
    await user.click(screen.getByRole('button', { name: /检\s*索/ }));
    expect(await screen.findByText('检索失败')).toBeInTheDocument();
    expect(await screen.findByText('未找到相关证据，请尝试不同查询词')).toBeInTheDocument();
  });

  it('知识条目可查看详情、删除并触发整理', async () => {
    asAdmin();
    const user = userEvent.setup();
    articlesMock.mockResolvedValue({ items: [ARTICLE_ITEM], total: 1 });
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    expect(await screen.findByText('JWT 认证经验')).toBeInTheDocument();
    expect(screen.getByText('api_design')).toBeInTheDocument();
    expect(screen.getByText('jwt')).toBeInTheDocument();
    expect(screen.getByText(/来源证据 3 条/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /查\s*看/ }));
    expect(await screen.findByText('知识条目正文内容')).toBeInTheDocument();
    expect(screen.getAllByText('关于令牌认证的摘要').length).toBeGreaterThan(0);
    await user.click(screen.getByRole('button', { name: /Close/ }));

    await user.click(screen.getByRole('button', { name: /删\s*除/ }));
    expect(await screen.findByText('确定删除该知识条目？')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('已删除知识条目')).toBeInTheDocument();
    expect(articleDeleteMock).toHaveBeenCalledWith('a1');

    await user.click(screen.getByRole('button', { name: /整理知识/ }));
    expect(await screen.findByText('整理完成，生成 5 条知识条目')).toBeInTheDocument();
    expect(organizeMock).toHaveBeenCalledWith(10);
  });

  it('知识条目删除失败与整理失败时提示', async () => {
    asAdmin();
    articleDeleteMock.mockRejectedValue(new Error('delete'));
    organizeMock.mockRejectedValue(new Error('organize'));
    const user = userEvent.setup();
    articlesMock.mockResolvedValue({ items: [ARTICLE_ITEM], total: 1 });
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    await user.click(await screen.findByRole('button', { name: /删\s*除/ }));
    await user.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('删除失败')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /整理知识/ }));
    expect(await screen.findByText('知识整理失败（需已注册可用模型 Agent）')).toBeInTheDocument();
  });

  it('业务本体展示概念层级与同义词', async () => {
    ontologyMock.mockResolvedValue({ concepts: [CONCEPT_ITEM] });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText(/业务本体 \(Ontology\) · 对齐业务/));
    expect(await screen.findByText('JWT 认证')).toBeInTheDocument();
    expect(screen.getByText('基于令牌的认证方式')).toBeInTheDocument();
    expect(screen.getByText('父概念: p1234567...')).toBeInTheDocument();
    expect(screen.getByText('Token Auth')).toBeInTheDocument();
    expect(screen.getByText('令牌认证')).toBeInTheDocument();
  });

  it('管理员添加概念：校验必填并在成功后提交同义词数组', async () => {
    asAdmin();
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText(/业务本体 \(Ontology\) · 对齐业务/));
    await user.click(screen.getByRole('button', { name: /添加概念/ }));
    expect(await screen.findByText('添加业务概念')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('请输入概念名称')).toBeInTheDocument();
    expect(ontologyCreateMock).not.toHaveBeenCalled();

    await user.type(screen.getByPlaceholderText('如：JWT 认证'), '刷新令牌');
    await user.type(screen.getByPlaceholderText(/令牌认证, Token Auth/), 'Refresh Token，令牌续期');
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));

    await waitFor(() =>
      expect(ontologyCreateMock).toHaveBeenCalledWith(
        expect.objectContaining({
          name: '刷新令牌',
          synonyms: ['Refresh Token', '令牌续期'],
        }),
      ),
    );
    expect(await screen.findByText('概念已添加')).toBeInTheDocument();
  });

  it('添加概念接口失败时静默保留弹窗', async () => {
    asAdmin();
    ontologyCreateMock.mockRejectedValue(new Error('create'));
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText(/业务本体 \(Ontology\) · 对齐业务/));
    await user.click(screen.getByRole('button', { name: /添加概念/ }));
    await user.type(await screen.findByPlaceholderText('如：JWT 认证'), '新概念');
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));

    await waitFor(() => expect(ontologyCreateMock).toHaveBeenCalled());
    expect(screen.queryByText('概念已添加')).not.toBeInTheDocument();
    expect(screen.getByText('添加业务概念')).toBeInTheDocument();
  });

  it('事实知识查询展示三层结果', async () => {
    queryMock.mockResolvedValue({
      concepts: [{ id: 'c1', name: 'JWT' }],
      articles: [{ id: 'a1', title: '文章标题', summary: '文章摘要' }],
      evidence: [
        {
          document: '事实证据',
          metadata: { agent_type: 'ReviewAgent' },
          score: 0.9,
        },
      ],
    });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('事实知识查询'));
    expect(screen.getByText('输入查询词后开始事实知识查询')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /查\s*询/ }));
    expect(queryMock).not.toHaveBeenCalled();

    await user.type(screen.getByPlaceholderText(/返回业务概念/), 'JWT');
    await user.click(screen.getByRole('button', { name: /查\s*询/ }));

    expect(await screen.findByText('文章标题')).toBeInTheDocument();
    expect(screen.getByText('事实证据')).toBeInTheDocument();
    expect(screen.getByText('相似度: 90%')).toBeInTheDocument();
    expect(screen.getAllByText('ReviewAgent').length).toBeGreaterThan(0);
  });

  it('事实知识查询的空结果展示各层空态', async () => {
    queryMock.mockResolvedValue({ concepts: [], articles: [], evidence: [] });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('事实知识查询'));
    await user.type(screen.getByPlaceholderText(/返回业务概念/), '空查询');
    await user.click(screen.getByRole('button', { name: /查\s*询/ }));

    expect(await screen.findByText('无对齐概念')).toBeInTheDocument();
    expect(screen.getByText('无匹配知识条目')).toBeInTheDocument();
    expect(screen.getByText('无匹配证据')).toBeInTheDocument();
  });

  it('事实知识查询失败时提示', async () => {
    queryMock.mockRejectedValue(new Error('query'));
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('事实知识查询'));
    await user.type(screen.getByPlaceholderText(/返回业务概念/), '失败查询');
    await user.click(screen.getByRole('button', { name: /查\s*询/ }));
    expect(await screen.findByText('事实知识查询失败')).toBeInTheDocument();
    expect(screen.getByText('输入查询词后开始事实知识查询')).toBeInTheDocument();
  });

  it('添加概念弹窗可取消关闭', async () => {
    asAdmin();
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText(/业务本体 \(Ontology\) · 对齐业务/));
    await user.click(screen.getByRole('button', { name: /添加概念/ }));
    expect(await screen.findByText('添加业务概念')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /取\s*消/ }));
    // jsdom 不跑关闭动画，弹窗 DOM 仍保留；这里验证取消后页面仍可再次打开弹窗
    await user.click(screen.getByRole('button', { name: /添加概念/ }));
    expect(await screen.findByText('添加业务概念')).toBeInTheDocument();
  });

  it('接口缺省 items / results 字段时使用空数组兜底', async () => {
    statsMock.mockResolvedValue({});
    docsMock.mockResolvedValue({});
    articlesMock.mockResolvedValue({});
    ontologyMock.mockResolvedValue({});
    searchMock.mockResolvedValue({});
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('语义检索'));
    await user.type(screen.getByPlaceholderText(/语义检索证据/), '兜底查询');
    await user.click(screen.getByRole('button', { name: /检\s*索/ }));
    expect(await screen.findByText('未找到相关证据，请尝试不同查询词')).toBeInTheDocument();
  });

  it('持久化路径为空时展示默认目录', async () => {
    statsMock.mockResolvedValue({
      total_documents: 0,
      collection_name: 'iacp_knowledge',
      persist_dir: '',
    });
    renderKnowledge();

    expect(await screen.findByText(/backend\/chroma_db\//)).toBeInTheDocument();
  });
});
