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
const articleVisibilityMock = vi.fn();
const qualityMock = vi.fn();
const graphRelatedMock = vi.fn();
const graphImpactMock = vi.fn();
const graphTraceMock = vi.fn();
const graphProjectMock = vi.fn();
const graphTaskMock = vi.fn();
const graphRebuildMock = vi.fn();
const articleGetMock = vi.fn();
const meMock = vi.fn();
const teamListMock = vi.fn();
const projectListMock = vi.fn();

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
      articleVisibility: (...a: unknown[]) => articleVisibilityMock(...a),
      quality: (...a: unknown[]) => qualityMock(...a),
      ontologyCreate: (...a: unknown[]) => ontologyCreateMock(...a),
      graphRelated: (...a: unknown[]) => graphRelatedMock(...a),
      graphFileImpact: (...a: unknown[]) => graphImpactMock(...a),
      graphTrace: (...a: unknown[]) => graphTraceMock(...a),
      graphProject: (...a: unknown[]) => graphProjectMock(...a),
      graphTask: (...a: unknown[]) => graphTaskMock(...a),
      graphRebuild: (...a: unknown[]) => graphRebuildMock(...a),
      articleGet: (...a: unknown[]) => articleGetMock(...a),
    },
    userApi: { ...actual.userApi, me: (...a: unknown[]) => meMock(...a) },
    teamApi: { ...actual.teamApi, list: (...a: unknown[]) => teamListMock(...a) },
    projectApi: { ...actual.projectApi, list: (...a: unknown[]) => projectListMock(...a) },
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
  visibility: 'private',
  // 服务端下发的可管理标记（所有者/管理员为 true）
  can_manage: true,
};

const QUALITY_REPORT = {
  total: 3,
  scanned: 3,
  scan_limit: 500,
  flagged: 2,
  issue_counts: {
    empty_content: 1,
    too_short: 0,
    duplicate: 2,
    suspicious_instruction: 0,
    possible_secret: 0,
  },
  duplicates: [{ content_hash: 'abcdef1234567890', count: 2, article_ids: ['a1', 'a2'] }],
  samples: [
    { id: 'a1', title: 'JWT 认证经验', issues: ['duplicate'] },
    { id: 'a2', title: '空壳条目', issues: ['empty_content'] },
  ],
  generated_at: '2026-12-11T02:00:00Z',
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
    articleVisibilityMock.mockReset();
    qualityMock.mockReset();
    graphRelatedMock.mockReset();
    graphImpactMock.mockReset();
    graphTraceMock.mockReset();
    graphProjectMock.mockReset();
    graphTaskMock.mockReset();
    graphRebuildMock.mockReset();
    articleGetMock.mockReset();
    articleGetMock.mockResolvedValue(ARTICLE_ITEM);
    meMock.mockReset();
    teamListMock.mockReset();
    projectListMock.mockReset();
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
    articleVisibilityMock.mockResolvedValue({ ...ARTICLE_ITEM, visibility: 'team' });
    qualityMock.mockResolvedValue(QUALITY_REPORT);
    // 共享弹窗依赖：当前用户 / 可选团队 / 可选项目
    meMock.mockResolvedValue({ id: 'u1', role: 'admin', team_id: 't1' });
    teamListMock.mockResolvedValue({
      items: [{ id: 't1', name: '研发部', description: '', member_count: 3 }],
    });
    projectListMock.mockResolvedValue({ items: [], total: 0 });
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
    // 非管理员且非条目所有者：服务端下发 can_manage=false，不显示共享/删除
    articlesMock.mockResolvedValue({
      items: [{ ...ARTICLE_ITEM, can_manage: false }],
      total: 1,
    });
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
    expect(await screen.findByText('删除失败：只有条目所有者可以删除')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /整理知识/ }));
    expect(await screen.findByText('知识整理失败（需已注册可用模型 Agent）')).toBeInTheDocument();
  });

  it('共享弹窗可把条目设为团队可见', async () => {
    const user = userEvent.setup();
    articlesMock.mockResolvedValue({ items: [ARTICLE_ITEM], total: 1 });
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    await user.click(await screen.findByRole('button', { name: /共\s*享/ }));
    expect(await screen.findByText('共享知识条目')).toBeInTheDocument();

    // 切换可见范围为团队，并选择本人团队
    await user.click(screen.getByText('私有：仅自己可见'));
    await user.click(await screen.findByText('团队可见：同团队成员可读'));
    expect(await screen.findByText(/只能共享给本人所属团队/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    await waitFor(() =>
      expect(articleVisibilityMock).toHaveBeenCalledWith('a1', {
        visibility: 'team',
        project_id: null,
        team_id: 't1',
      }),
    );
    expect(await screen.findByText('可见范围已更新')).toBeInTheDocument();
    expect(articlesMock).toHaveBeenCalledTimes(2);
  });

  it('共享失败时展示后端给出的原因', async () => {
    const user = userEvent.setup();
    articlesMock.mockResolvedValue({ items: [ARTICLE_ITEM], total: 1 });
    articleVisibilityMock.mockRejectedValue({
      response: { data: { detail: '只能共享给本人所属的团队' } },
    });
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    await user.click(await screen.findByRole('button', { name: /共\s*享/ }));
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));

    expect(await screen.findByText('只能共享给本人所属的团队')).toBeInTheDocument();
  });

  it('质量检测 Tab 按需加载并展示问题分布', async () => {
    const user = userEvent.setup();
    renderKnowledge();

    // 进页面不扫描，切到质量检测才发请求
    expect(qualityMock).not.toHaveBeenCalled();
    await user.click(await screen.findByText('质量检测'));

    expect(await screen.findByText('可见条目总数')).toBeInTheDocument();
    expect(qualityMock).toHaveBeenCalledWith(500);
    expect(screen.getByText('命中问题条目')).toBeInTheDocument();
    expect(await screen.findByText('空壳条目')).toBeInTheDocument();
    expect(screen.getByText('重复内容分组（同指纹视为重复）')).toBeInTheDocument();
  });

  it('没有 can_manage 的共享条目不显示共享与删除', async () => {
    const user = userEvent.setup();
    articlesMock.mockResolvedValue({
      items: [{ ...ARTICLE_ITEM, can_manage: false, visibility: 'public' }],
      total: 1,
    });
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    expect(await screen.findByText('JWT 认证经验')).toBeInTheDocument();
    expect(screen.getByText('公开')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /删\s*除/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /共\s*享/ })).not.toBeInTheDocument();
  });

  it('条目超过单页上限时可继续加载', async () => {
    const user = userEvent.setup();
    articlesMock.mockResolvedValueOnce({ items: [ARTICLE_ITEM], total: 3 }).mockResolvedValueOnce({
      items: [
        { ...ARTICLE_ITEM, id: 'a2', title: '第二条知识' },
        { ...ARTICLE_ITEM, id: 'a3', title: '第三条知识' },
      ],
      total: 3,
    });
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (3)'));
    expect(await screen.findByText('JWT 认证经验')).toBeInTheDocument();
    // 只拉到 1 条但有 3 条：出现"加载更多"
    await user.click(screen.getByRole('button', { name: /加载更多/ }));

    expect(await screen.findByText('第二条知识')).toBeInTheDocument();
    expect(screen.getByText('第三条知识')).toBeInTheDocument();
    expect(articlesMock).toHaveBeenLastCalledWith(1, 200);
    // 全部加载完就不再显示
    expect(screen.queryByRole('button', { name: /加载更多/ })).not.toBeInTheDocument();
  });

  it('条目未超过单页上限时不显示加载更多', async () => {
    const user = userEvent.setup();
    articlesMock.mockResolvedValue({ items: [ARTICLE_ITEM], total: 1 });
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    expect(await screen.findByText('JWT 认证经验')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /加载更多/ })).not.toBeInTheDocument();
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

  it('关系图谱：查询两个概念的关联路径并渲染节点链', async () => {
    graphRelatedMock.mockResolvedValue({
      enabled: true,
      paths: [
        {
          length: 2,
          nodes: [
            { labels: ['Concept'], properties: { concept_id: 'c1', name: 'JWT 认证' } },
            { labels: ['KnowledgeArticle'], properties: { title: '令牌经验' } },
            { labels: ['Concept'], properties: { concept_id: 'c2', name: '会话安全' } },
          ],
        },
      ],
    });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('关系图谱 (Neo4j)'));
    expect(screen.getByText('填写两个概念的 ID 后查询它们在图上的关联路径')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /查询路径/ }));
    expect(graphRelatedMock).not.toHaveBeenCalled();

    await user.type(screen.getByPlaceholderText('概念 A 的 concept_id'), 'c1');
    await user.type(screen.getByPlaceholderText('概念 B 的 concept_id'), 'c2');
    await user.click(screen.getByRole('button', { name: /查询路径/ }));

    expect(await screen.findByText('JWT 认证')).toBeInTheDocument();
    expect(screen.getByText('令牌经验')).toBeInTheDocument();
    expect(screen.getByText('会话安全')).toBeInTheDocument();
    expect(screen.getByText('路径 1 · 2 跳')).toBeInTheDocument();
    expect(graphRelatedMock).toHaveBeenCalledWith('c1', 'c2');
  });

  it('关系图谱：图投影未启用时展示降级说明', async () => {
    graphRelatedMock.mockResolvedValue({ enabled: false, paths: [] });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('关系图谱 (Neo4j)'));
    await user.type(screen.getByPlaceholderText('概念 A 的 concept_id'), 'c1');
    await user.type(screen.getByPlaceholderText('概念 B 的 concept_id'), 'c2');
    await user.click(screen.getByRole('button', { name: /查询路径/ }));

    expect(await screen.findByText('图投影未启用或查询失败')).toBeInTheDocument();
  });

  it('关系图谱：文件影响面展示任务与节点，查询失败时提示', async () => {
    graphImpactMock.mockResolvedValue({
      enabled: true,
      tasks: [
        {
          task_id: 'task-abcdef123456',
          task_status: 'completed',
          subtask_id: 's1',
          node_id: 'n1',
          agent_type: 'CodeAgent',
        },
      ],
    });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('关系图谱 (Neo4j)'));
    await user.type(screen.getByPlaceholderText('项目内相对路径，如 src/main.py'), 'src/main.py');
    await user.click(screen.getByRole('button', { name: /查询影响面/ }));

    expect(await screen.findByText('n1')).toBeInTheDocument();
    expect(screen.getByText('completed')).toBeInTheDocument();
    expect(graphImpactMock).toHaveBeenCalledWith('src/main.py');

    graphImpactMock.mockRejectedValueOnce({ response: { data: { detail: '图库不可用' } } });
    await user.click(screen.getByRole('button', { name: /查询影响面/ }));
    expect(await screen.findByText('图库不可用')).toBeInTheDocument();
  });

  it('查看详情时拉取最新条目，失败则回退列表数据', async () => {
    asAdmin();
    const user = userEvent.setup();
    articlesMock.mockResolvedValue({ items: [ARTICLE_ITEM], total: 1 });
    articleGetMock.mockResolvedValueOnce({ ...ARTICLE_ITEM, content: '服务端最新正文' });
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    await screen.findByText('JWT 认证经验');
    await user.click(screen.getByRole('button', { name: /查\s*看/ }));

    expect(await screen.findByText('服务端最新正文')).toBeInTheDocument();
    expect(articleGetMock).toHaveBeenCalledWith(ARTICLE_ITEM.id);

    // 详情接口失败时继续展示列表里的正文，不打断阅读
    articleGetMock.mockRejectedValueOnce(new Error('network'));
    await user.click(screen.getByRole('button', { name: /查\s*看/ }));
    expect(await screen.findByText('知识条目正文内容')).toBeInTheDocument();
  });

  it('关系图谱：概念多跳追溯展示节点、关系与降级说明', async () => {
    graphTraceMock.mockResolvedValue({
      enabled: true,
      concept_id: 'c1',
      nodes: [
        { labels: ['Concept'], properties: { concept_id: 'c1', name: 'JWT 认证' } },
        { labels: ['KnowledgeArticle'], properties: { article_id: 'a1', title: '令牌经验' } },
      ],
      relationships: [{ type: 'DESCRIBED_BY', start: 'c1', end: 'a1' }],
    });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('关系图谱 (Neo4j)'));
    // 非管理员看不到重建入口
    expect(screen.queryByRole('button', { name: /重建图投影/ })).not.toBeInTheDocument();

    await user.type(screen.getByPlaceholderText('concept_id'), 'c1');
    await user.click(screen.getByRole('button', { name: /追\s*溯/ }));

    expect(await screen.findByText('DESCRIBED_BY')).toBeInTheDocument();
    expect(screen.getByText('JWT 认证')).toBeInTheDocument();
    expect(graphTraceMock).toHaveBeenCalledWith('c1');

    graphTraceMock.mockResolvedValueOnce({ enabled: false, nodes: [], relationships: [] });
    await user.click(screen.getByRole('button', { name: /追\s*溯/ }));
    expect((await screen.findAllByText('图投影未启用或查询失败')).length).toBeGreaterThan(0);
  });

  it('关系图谱：项目概念与任务执行血缘查询', async () => {
    graphProjectMock.mockResolvedValue({
      enabled: true,
      concepts: [{ concept_id: 'c1', name: 'JWT 认证', articles: ['a1', 'a2', 'a3', 'a4'] }],
    });
    graphTaskMock.mockResolvedValue({
      enabled: true,
      task: { task_id: 't1', status: 'completed', runtime_profile: 'pro' },
      subtasks: [{ subtask_id: 's1', node_id: 'n1', status: 'done', agent_type: 'CodeAgent' }],
      agents: [{ agent_type: 'CodeAgent' }],
      files: [{ path: 'src/a.py' }],
    });
    const user = userEvent.setup();
    renderKnowledge();
    await user.click(await screen.findByText('关系图谱 (Neo4j)'));

    await user.type(screen.getByPlaceholderText('项目 ID'), 'p1');
    await user.click(screen.getByRole('button', { name: /查询项目概念/ }));
    expect(await screen.findByText('c1')).toBeInTheDocument();
    expect(screen.getByText('+1')).toBeInTheDocument();
    expect(graphProjectMock).toHaveBeenCalledWith('p1');

    await user.type(screen.getByPlaceholderText('任务 ID'), 't1');
    await user.click(screen.getByRole('button', { name: /查询任务血缘/ }));
    expect(await screen.findByText('src/a.py')).toBeInTheDocument();
    expect(screen.getByText('done')).toBeInTheDocument();
    expect(graphTaskMock).toHaveBeenCalledWith('t1');
  });

  it('关系图谱：管理员可重建图投影并展示计数', async () => {
    asAdmin();
    graphRebuildMock.mockResolvedValue({
      enabled: true,
      concepts: 3,
      articles: 4,
      evidence: 5,
      tasks: 2,
      subtasks: 6,
      agents: 1,
      files: 7,
    });
    const user = userEvent.setup();
    renderKnowledge();
    await user.click(await screen.findByText('关系图谱 (Neo4j)'));

    await user.click(screen.getByRole('button', { name: /重建图投影/ }));
    await user.click(await screen.findByRole('button', { name: /开始重建/ }));

    await waitFor(() => expect(graphRebuildMock).toHaveBeenCalled());
    expect(await screen.findByText(/概念 3 · 文章 4 · 证据 5/)).toBeInTheDocument();
  });

  it('关系图谱：节点标签与关系值的空值、数组、数字兜底', async () => {
    graphTraceMock.mockResolvedValue({
      enabled: true,
      nodes: [
        { labels: [], properties: { path: '/src/a.py' } },
        { labels: ['留白标签'], properties: { title: '   ' } },
        { labels: [], properties: { project_id: 42 } },
        { labels: [], properties: {} },
        { labels: ['Concept'] },
        { labels: [], properties: { article_id: 'a1', concept_id: 'c1' } },
      ],
      relationships: [{ type: 'REL', start: null, end: ['x', 'y'] }],
    });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('关系图谱 (Neo4j)'));
    await user.type(screen.getByPlaceholderText('concept_id'), 'c1');
    await user.click(screen.getByRole('button', { name: /追\s*溯/ }));

    expect(await screen.findByText('/src/a.py')).toBeInTheDocument();
    expect(screen.getByText('留白标签')).toBeInTheDocument();
    expect(screen.getByText('42')).toBeInTheDocument();
    expect(screen.getAllByText('节点').length).toBeGreaterThan(0);
    expect(screen.getByText('Concept')).toBeInTheDocument();
    expect(screen.getByText('c1')).toBeInTheDocument();
    // 关系表里 start=null 显示 '-'，end 为数组时用逗号拼接
    expect(screen.getByText('-')).toBeInTheDocument();
    expect(screen.getByText('x, y')).toBeInTheDocument();
  });

  it('关系图谱：空结果与未启用时展示各卡片空态', async () => {
    graphTraceMock.mockResolvedValue({ enabled: true, nodes: [], relationships: [] });
    graphRelatedMock.mockResolvedValue({ enabled: true, paths: [] });
    graphProjectMock.mockResolvedValue({ enabled: false, concepts: [] });
    graphTaskMock.mockResolvedValue({ enabled: true, task: null, subtasks: [], files: [] });
    graphImpactMock.mockResolvedValue({ enabled: false, tasks: [] });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('关系图谱 (Neo4j)'));

    await user.type(screen.getByPlaceholderText('concept_id'), 'c1');
    await user.click(screen.getByRole('button', { name: /追\s*溯/ }));
    expect(
      await screen.findByText('图中没有该概念（未投影或 concept_id 不正确）'),
    ).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText('概念 A 的 concept_id'), 'c1');
    await user.type(screen.getByPlaceholderText('概念 B 的 concept_id'), 'c2');
    await user.click(screen.getByRole('button', { name: /查询路径/ }));
    expect(await screen.findByText('两个概念之间没有可达路径')).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText('项目 ID'), 'p1');
    await user.click(screen.getByRole('button', { name: /查询项目概念/ }));
    expect(await screen.findByText('图投影未启用或查询失败')).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText('任务 ID'), 't1');
    await user.click(screen.getByRole('button', { name: /查询任务血缘/ }));
    expect(
      await screen.findByText('图中没有该任务（未投影、已被清理或不属于当前账号）'),
    ).toBeInTheDocument();

    // 任务存在但没有触及文件时展示"无"
    graphTaskMock.mockResolvedValueOnce({
      enabled: true,
      task: { task_id: 't1', status: 'completed', runtime_profile: '' },
      subtasks: [],
      files: [],
    });
    await user.click(screen.getByRole('button', { name: /查询任务血缘/ }));
    expect(await screen.findByText('触及文件：')).toBeInTheDocument();
    expect(screen.getByText('无')).toBeInTheDocument();

    // 图投影未启用时任务血缘卡片降级为提示
    graphTaskMock.mockResolvedValueOnce({ enabled: false, task: null, subtasks: [], files: [] });
    await user.click(screen.getByRole('button', { name: /查询任务血缘/ }));
    await waitFor(() =>
      expect(screen.getAllByText('图投影未启用或查询失败').length).toBeGreaterThanOrEqual(2),
    );

    await user.type(screen.getByPlaceholderText('项目内相对路径，如 src/main.py'), 'src/a.py');
    await user.click(screen.getByRole('button', { name: /查询影响面/ }));
    await waitFor(() =>
      expect(screen.getAllByText('图投影未启用或查询失败').length).toBeGreaterThanOrEqual(3),
    );
  });

  it('关系图谱：项目概念与文件影响面缺省字段兜底展示', async () => {
    graphProjectMock.mockResolvedValue({
      enabled: true,
      concepts: [{ concept_id: 'c9', name: '', articles: undefined }],
    });
    graphImpactMock.mockResolvedValue({
      enabled: true,
      tasks: [
        {
          task_id: 'task-abcdef1234',
          task_status: '',
          subtask_id: 'subtask-abcdef',
          node_id: '',
        },
      ],
    });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('关系图谱 (Neo4j)'));
    await user.type(screen.getByPlaceholderText('项目 ID'), 'p1');
    await user.click(screen.getByRole('button', { name: /查询项目概念/ }));

    // 名称为空时退回 concept_id，知识来源缺省显示"无"
    expect((await screen.findAllByText('c9')).length).toBeGreaterThan(0);
    expect(screen.getByText('无')).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText('项目内相对路径，如 src/main.py'), 'src/a.py');
    await user.click(screen.getByRole('button', { name: /查询影响面/ }));

    expect(await screen.findByText('-')).toBeInTheDocument();
    expect(screen.getByText('subtask-')).toBeInTheDocument();
  });

  it('关系图谱：必填校验与各查询失败时的兜底提示', async () => {
    asAdmin();
    // 后端 5xx 且无 detail 时才走页面兜底文案（裸 Error 的 message 会被原样展示）
    const noDetail = () => ({ response: { status: 500, data: {} } });
    graphTraceMock.mockRejectedValue(noDetail());
    graphRelatedMock.mockRejectedValue(noDetail());
    graphProjectMock.mockRejectedValue(noDetail());
    graphTaskMock.mockRejectedValue(noDetail());
    graphImpactMock.mockRejectedValue(noDetail());
    graphRebuildMock.mockRejectedValue(noDetail());
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('关系图谱 (Neo4j)'));

    await user.click(screen.getByRole('button', { name: /追\s*溯/ }));
    expect(await screen.findByText('请填写 concept_id')).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText('concept_id'), 'c1');
    await user.click(screen.getByRole('button', { name: /追\s*溯/ }));
    expect(await screen.findByText('概念追溯失败')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /查询路径/ }));
    expect(await screen.findByText('请填写两个概念的 ID')).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText('概念 A 的 concept_id'), 'c1');
    await user.type(screen.getByPlaceholderText('概念 B 的 concept_id'), 'c2');
    await user.click(screen.getByRole('button', { name: /查询路径/ }));
    expect(await screen.findByText('关联路径查询失败')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /查询项目概念/ }));
    expect(await screen.findByText('请填写项目 ID')).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText('项目 ID'), 'p1');
    await user.click(screen.getByRole('button', { name: /查询项目概念/ }));
    expect(await screen.findByText('项目概念查询失败')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /查询任务血缘/ }));
    expect(await screen.findByText('请填写任务 ID')).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText('任务 ID'), 't1');
    await user.click(screen.getByRole('button', { name: /查询任务血缘/ }));
    expect(await screen.findByText('任务血缘查询失败')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /查询影响面/ }));
    expect(await screen.findByText('请填写文件路径')).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText('项目内相对路径，如 src/main.py'), 'src/a.py');
    await user.click(screen.getByRole('button', { name: /查询影响面/ }));
    expect(await screen.findByText('文件影响面查询失败')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /重建图投影/ }));
    await user.click(screen.getByRole('button', { name: /开始重建/ }));
    expect(await screen.findByText('重建图投影失败')).toBeInTheDocument();
  });

  it('关系图谱重建：未启用与缺省计数分别降级展示', async () => {
    asAdmin();
    graphRebuildMock
      .mockResolvedValueOnce({ enabled: false })
      .mockResolvedValueOnce({ enabled: true });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('关系图谱 (Neo4j)'));

    await user.click(screen.getByRole('button', { name: /重建图投影/ }));
    await user.click(screen.getByRole('button', { name: /开始重建/ }));
    expect((await screen.findAllByText('图投影未启用，未执行重建')).length).toBeGreaterThan(0);

    await user.click(screen.getByRole('button', { name: /重建图投影/ }));
    await user.click(screen.getByRole('button', { name: /开始重建/ }));
    expect(
      await screen.findByText('图投影已重建：0 个概念 / 0 个任务 / 0 个文件'),
    ).toBeInTheDocument();
    expect(await screen.findByText(/重建完成：概念 0 · 文章 0 · 证据 0/)).toBeInTheDocument();
  });

  it('质量检测：扫描不完整时提示上限、空重复与空样例，并支持切换扫描条数', async () => {
    qualityMock
      .mockResolvedValueOnce({
        total: 10,
        scanned: 3,
        scan_limit: 100,
        flagged: 0,
        issue_counts: {},
        duplicates: [],
        samples: [],
        generated_at: '2026-12-11T02:00:00Z',
      })
      .mockResolvedValueOnce({
        total: 3,
        scanned: 3,
        scan_limit: 100,
        flagged: 1,
        issue_counts: { duplicate: 1 },
        duplicates: [{ content_hash: 'abcdef1234567890', count: 2, article_ids: ['a1'] }],
        samples: [{ id: 'a1', title: '', issues: ['duplicate', 'unknown_issue'] }],
        generated_at: '2026-12-11T02:00:00Z',
      });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('质量检测'));
    expect(await screen.findByText(/本次只统计了最近 3 条/)).toBeInTheDocument();
    expect(screen.getByText('未发现重复内容')).toBeInTheDocument();
    expect(screen.getByText('扫描范围内未发现问题')).toBeInTheDocument();
    expect(qualityMock).toHaveBeenCalledWith(500);

    await user.click(screen.getByRole('combobox'));
    await user.click(await screen.findByText('扫描 100 条'));
    await user.click(screen.getByRole('button', { name: /开始检测/ }));
    await waitFor(() => expect(qualityMock).toHaveBeenLastCalledWith(100));

    expect(await screen.findByText('abcdef123456...')).toBeInTheDocument();
    expect(screen.getByText('(无标题)')).toBeInTheDocument();
    expect(screen.getByText('unknown_issue')).toBeInTheDocument();
    expect(screen.queryByText(/本次只统计了最近/)).not.toBeInTheDocument();
  });

  it('质量检测接口失败时提示', async () => {
    qualityMock.mockRejectedValue(new Error('quality'));
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('质量检测'));
    expect(await screen.findByText('获取知识质量报告失败')).toBeInTheDocument();
  });

  it('加载更多条目失败时提示且保留已加载条目', async () => {
    articlesMock
      .mockResolvedValueOnce({ items: [ARTICLE_ITEM], total: 3 })
      .mockRejectedValueOnce(new Error('more'));
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (3)'));
    await user.click(await screen.findByRole('button', { name: /加载更多/ }));

    expect(await screen.findByText('加载更多知识条目失败')).toBeInTheDocument();
    expect(screen.getByText('JWT 认证经验')).toBeInTheDocument();
    expect(articlesMock).toHaveBeenLastCalledWith(1, 200);
  });

  it('加载更多返回缺省字段时使用空数组与 0 兜底', async () => {
    articlesMock
      .mockResolvedValueOnce({ items: [ARTICLE_ITEM], total: 3 })
      .mockResolvedValueOnce({});
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (3)'));
    await user.click(await screen.findByRole('button', { name: /加载更多/ }));

    await waitFor(() =>
      expect(screen.queryByRole('button', { name: /加载更多/ })).not.toBeInTheDocument(),
    );
    expect(screen.getByText('JWT 认证经验')).toBeInTheDocument();
    expect(await screen.findByText(/整理知识 \(0\)/)).toBeInTheDocument();
  });

  it('共享：项目可见时按项目提交并回填缺省可见性', async () => {
    // teams 缺省 items，projects 提供可选项；条目缺省 visibility / project_id
    teamListMock.mockResolvedValue({});
    projectListMock.mockResolvedValue({ items: [{ id: 'p9', name: '项目九' }], total: 1 });
    articlesMock.mockResolvedValue({
      items: [{ ...ARTICLE_ITEM, visibility: undefined, project_id: undefined, team_id: 't9' }],
      total: 1,
    });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    expect(await screen.findByText('JWT 认证经验')).toBeInTheDocument();
    expect(screen.getByText('私有')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /共\s*享/ }));
    await user.click(await screen.findByText('私有：仅自己可见'));
    await user.click(await screen.findByText('项目可见：项目成员可读'));

    const combos = screen.getAllByRole('combobox');
    await user.click(combos[combos.length - 1]);
    await user.click(await screen.findByText('项目九'));
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));

    await waitFor(() =>
      expect(articleVisibilityMock).toHaveBeenCalledWith('a1', {
        visibility: 'project',
        project_id: 'p9',
        team_id: null,
      }),
    );
    expect(await screen.findByText('可见范围已更新')).toBeInTheDocument();
  });

  it('未加入团队时共享给团队被校验拦截并给出提示', async () => {
    meMock.mockResolvedValue({ id: 'u1', role: 'user' });
    // 项目列表缺省 items 字段，走空数组兜底
    projectListMock.mockResolvedValue({});
    teamListMock.mockResolvedValue({
      items: [{ id: 't1', name: '研发部', description: '', member_count: 3 }],
    });
    articlesMock.mockResolvedValue({ items: [ARTICLE_ITEM], total: 1 });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    await user.click(await screen.findByRole('button', { name: /共\s*享/ }));
    await user.click(await screen.findByText('私有：仅自己可见'));
    await user.click(await screen.findByText('团队可见：同团队成员可读'));

    expect(
      await screen.findByText('你尚未加入任何团队，请联系管理员分配后再共享'),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('请选择团队')).toBeInTheDocument();
    expect(articleVisibilityMock).not.toHaveBeenCalled();
  });

  it('共享依赖拉取失败时仍可保存，失败信息缺省时用兜底文案', async () => {
    const noDetail = () => ({ response: { status: 500, data: {} } });
    teamListMock.mockRejectedValue(noDetail());
    projectListMock.mockRejectedValue(noDetail());
    articleVisibilityMock.mockRejectedValue(noDetail());
    articlesMock.mockResolvedValue({ items: [ARTICLE_ITEM], total: 1 });
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    await user.click(screen.getByRole('button', { name: /共\s*享/ }));
    await user.click(screen.getByRole('button', { name: /保\s*存/ }));

    expect(await screen.findByText('更新可见范围失败')).toBeInTheDocument();

    // 项目列表为空时下拉给出空提示
    await user.click(screen.getByText('私有：仅自己可见'));
    await user.click(await screen.findByText('项目可见：项目成员可读'));
    const combos = screen.getAllByRole('combobox');
    await user.click(combos[combos.length - 1]);
    expect(await screen.findByText('没有可用项目')).toBeInTheDocument();
  });

  it('条目与详情缺省可见性、领域与标签时按私有渲染', async () => {
    const plainArticle = {
      ...ARTICLE_ITEM,
      visibility: undefined,
      domain: undefined,
      tags: undefined,
      content: '缺省字段正文',
    };
    articlesMock.mockResolvedValue({ items: [plainArticle], total: 1 });
    articleGetMock.mockResolvedValue(plainArticle);
    const user = userEvent.setup();
    renderKnowledge();

    await user.click(await screen.findByText('知识库 (LLMWiki) · 整理知识 (1)'));
    expect(await screen.findByText('JWT 认证经验')).toBeInTheDocument();
    expect(screen.getByText('私有')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /查\s*看/ }));
    expect(await screen.findByText('缺省字段正文')).toBeInTheDocument();
    expect(screen.getAllByText('私有').length).toBeGreaterThan(1);
  });
});
