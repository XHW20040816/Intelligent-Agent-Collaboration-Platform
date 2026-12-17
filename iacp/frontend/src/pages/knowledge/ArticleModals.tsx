import { Alert, Form, Input, Modal, Select, Space, Tag, Typography } from 'antd';
import dayjs from 'dayjs';

import type { KnowledgeVisibility } from '../../types';

import { useKnowledge } from './context';
import { visibilityMeta } from './meta';

/** 知识条目详情：正文较长，单独弹窗阅读 */
export function ArticleDetailModal() {
  const { articleDetail, setArticleDetail } = useKnowledge();

  return (
    <Modal
      title={articleDetail?.title}
      open={!!articleDetail}
      onCancel={() => setArticleDetail(null)}
      footer={null}
      width={720}
    >
      {articleDetail && (
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
          <Space size={4} wrap>
            <Tag color={visibilityMeta[articleDetail.visibility || 'private']?.color}>
              {visibilityMeta[articleDetail.visibility || 'private']?.label}
            </Tag>
            {articleDetail.domain && <Tag color="green">{articleDetail.domain}</Tag>}
            {articleDetail.tags?.map((t) => (
              <Tag key={t} color="blue">
                {t}
              </Tag>
            ))}
          </Space>
          {articleDetail.summary && (
            <Typography.Text type="secondary">{articleDetail.summary}</Typography.Text>
          )}
          <pre
            tabIndex={0}
            style={{
              background: '#f3eee2',
              padding: 12,
              borderRadius: 6,
              fontSize: 12,
              whiteSpace: 'pre-wrap',
              maxHeight: 400,
              overflow: 'auto',
              border: '1px solid #e0d8c5',
            }}
          >
            {articleDetail.content}
          </pre>
          <Typography.Text type="secondary" style={{ fontSize: 11 }}>
            来源证据 {articleDetail.source_count} 条 · 创建于{' '}
            {dayjs(articleDetail.created_at).format('YYYY-MM-DD HH:mm:ss')}
          </Typography.Text>
        </Space>
      )}
    </Modal>
  );
}

/** 共享 / 可见性：只能共享给本人有权限的项目或所属团队 */
export function ShareArticleModal() {
  const {
    shareTarget,
    setShareTarget,
    shareForm,
    sharing,
    handleShare,
    me,
    teams,
    myProjects,
    isAdmin,
  } = useKnowledge();

  return (
    <Modal
      title="共享知识条目"
      open={!!shareTarget}
      onOk={handleShare}
      confirmLoading={sharing}
      onCancel={() => setShareTarget(null)}
      okText="保存"
      cancelText="取消"
    >
      <Form form={shareForm} layout="vertical">
        <Form.Item
          name="visibility"
          label="可见范围"
          rules={[{ required: true, message: '请选择可见范围' }]}
        >
          <Select
            options={[
              { value: 'private', label: '私有：仅自己可见' },
              { value: 'project', label: '项目可见：项目成员可读' },
              { value: 'team', label: '团队可见：同团队成员可读' },
              { value: 'public', label: '公开：所有登录用户可读' },
            ]}
          />
        </Form.Item>
        <Form.Item noStyle shouldUpdate={(prev, cur) => prev.visibility !== cur.visibility}>
          {({ getFieldValue }) => {
            const visibility = getFieldValue('visibility') as KnowledgeVisibility;
            if (visibility === 'project') {
              return (
                <Form.Item
                  name="project_id"
                  label="归属项目"
                  rules={[{ required: true, message: '请选择归属项目' }]}
                >
                  <Select
                    showSearch
                    optionFilterProp="label"
                    placeholder="从你有权限的项目中选择"
                    notFoundContent="没有可用项目"
                    options={myProjects.map((p) => ({ value: p.id, label: p.name }))}
                  />
                </Form.Item>
              );
            }
            if (visibility === 'team') {
              return (
                <Form.Item
                  name="team_id"
                  label="共享目标团队"
                  rules={[{ required: true, message: '请选择团队' }]}
                  extra={
                    me?.team_id
                      ? '只能共享给本人所属团队；管理员可跨团队共享'
                      : '你尚未加入任何团队，请联系管理员分配后再共享'
                  }
                >
                  <Select
                    placeholder="选择团队"
                    options={teams.map((team) => ({
                      value: team.id,
                      label: `${team.name}（${team.member_count} 人）`,
                      disabled: !isAdmin && team.id !== me?.team_id,
                    }))}
                  />
                </Form.Item>
              );
            }
            return null;
          }}
        </Form.Item>
        <Alert
          type="info"
          showIcon
          message="共享只作用于整理后的知识条目；原始任务产物（RAG 证据）仍严格按归属隔离。"
        />
      </Form>
    </Modal>
  );
}

/** 添加业务概念：同义词按逗号拆分后提交 */
export function ConceptCreateModal() {
  const { conceptModalOpen, setConceptModalOpen, conceptForm, handleConceptCreate } =
    useKnowledge();

  return (
    <Modal
      title="添加业务概念"
      open={conceptModalOpen}
      onOk={handleConceptCreate}
      onCancel={() => setConceptModalOpen(false)}
      okText="保存"
      cancelText="取消"
    >
      <Form form={conceptForm} layout="vertical">
        <Form.Item
          name="name"
          label="概念名称"
          rules={[{ required: true, message: '请输入概念名称' }]}
        >
          <Input placeholder="如：JWT 认证" />
        </Form.Item>
        <Form.Item name="definition" label="定义">
          <Input.TextArea rows={2} placeholder="概念的业务含义" />
        </Form.Item>
        <Form.Item name="domain" label="所属领域">
          <Input placeholder="如：api_design / web_backend" />
        </Form.Item>
        <Form.Item name="synonyms" label="同义词（逗号分隔）">
          <Input placeholder="如：令牌认证, Token Auth" />
        </Form.Item>
      </Form>
    </Modal>
  );
}
