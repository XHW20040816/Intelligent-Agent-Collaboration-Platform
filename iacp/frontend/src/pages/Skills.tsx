import { useEffect, useState, useCallback } from 'react';
import {
  Card,
  Table,
  Tag,
  Button,
  Space,
  Modal,
  Form,
  Input,
  Switch,
  Popconfirm,
  App,
  Select,
  Typography,
  Descriptions,
  Tooltip,
  Upload,
} from 'antd';
import {
  PlusOutlined,
  ReloadOutlined,
  EditOutlined,
  DeleteOutlined,
  SettingOutlined,
  UploadOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import { skillApi, tokenStore } from '../api';
import type { SkillConfig } from '../types';

// 技能的角色归属与"核心技能"标记都是表里的数据（config.agent_types / config.core_for），
// 这张清单只是给选择器用的展示文案：改这里不会改变后端行为，改勾选才会。
const AGENT_ROLES = [
  { value: 'plan_agent', label: '规划 PlanAgent' },
  { value: 'code_agent', label: '编码 CodeAgent' },
  { value: 'test_agent', label: '测试 TestAgent' },
  { value: 'review_agent', label: '审查 ReviewAgent' },
  { value: 'doc_agent', label: '文档 DocAgent' },
];

export default function Skills() {
  const [skills, setSkills] = useState<SkillConfig[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [editingSkill, setEditingSkill] = useState<SkillConfig | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);
  const [selectedSkill, setSelectedSkill] = useState<SkillConfig | null>(null);
  const [uploading, setUploading] = useState(false);
  // 附属文件（config.files）是技能的资源包，动辄几十万字符，不放进可编辑的 JSON 框：
  // 原样保存，编辑时透传，避免一次保存把 300KB base64 塞进 textarea 或丢掉。
  const [lockedFiles, setLockedFiles] = useState<Record<string, string> | null>(null);
  const [form] = Form.useForm();
  const { message } = App.useApp();
  const isAdmin = tokenStore.getUser()?.role === 'admin';

  const fetchSkills = useCallback(() => {
    setLoading(true);
    skillApi
      .list()
      .then(setSkills)
      .catch((error: unknown) => console.error(error))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    fetchSkills();
  }, [fetchSkills]);

  const handleCreate = () => {
    setEditingSkill(null);
    setLockedFiles(null);
    form.resetFields();
    form.setFieldsValue({ enabled: true, config: '{}', agent_types_pick: [], core_for_pick: [] });
    setModalOpen(true);
  };

  const handleEdit = (skill: SkillConfig) => {
    setEditingSkill(skill);
    // agent_types / core_for 各自有专门的选择器、files 是资源包，三者都从 JSON 里摘出去，
    // 避免几处互相覆盖，也避免把大段 base64 塞进编辑框
    const { agent_types, core_for, files, ...restConfig } = (skill.config ?? {}) as Record<
      string,
      unknown
    >;
    setLockedFiles((files as Record<string, string> | undefined) ?? null);
    form.setFieldsValue({
      name: skill.name,
      display_name: skill.display_name,
      description: skill.description,
      enabled: skill.enabled,
      content: skill.content,
      config: Object.keys(restConfig).length ? JSON.stringify(restConfig, null, 2) : '{}',
      agent_types_pick: Array.isArray(agent_types) ? agent_types : [],
      core_for_pick: Array.isArray(core_for) ? core_for : [],
    });
    setModalOpen(true);
  };

  const handleDelete = async (id: string) => {
    await skillApi.delete(id);
    message.success('已删除技能配置');
    fetchSkills();
  };

  const handleToggle = async (skill: SkillConfig) => {
    const updated = await skillApi.toggle(skill.id);
    setSkills((prev) => prev.map((s) => (s.id === skill.id ? updated : s)));
    message.success(`已${updated.enabled ? '启用' : '禁用'} ${skill.display_name}`);
  };

  const handleSubmit = async () => {
    const values = await form.validateFields();
    const { agent_types_pick, core_for_pick, ...rest } = values as Record<string, unknown>;
    // 选择器是这两个表字段的编辑界面，提交时合并回 config（后端只认 config）
    let base: Record<string, unknown> = {};
    if (typeof rest.config === 'string') {
      const text = rest.config.trim();
      if (text) {
        try {
          base = JSON.parse(text) as Record<string, unknown>;
        } catch {
          message.error('「其他配置参数」不是合法 JSON，未提交');
          return;
        }
      }
    } else if (rest.config && typeof rest.config === 'object') {
      base = rest.config as Record<string, unknown>;
    }
    const config = {
      ...base,
      agent_types: Array.isArray(agent_types_pick) ? agent_types_pick : [],
      core_for: Array.isArray(core_for_pick) ? core_for_pick : [],
      // 资源包不进 JSON 框，但保存时必须原样带走（否则前端改个名字就把脚本丢了）
      ...(lockedFiles ? { files: lockedFiles } : {}),
    };
    const payload = { ...rest, config };
    if (editingSkill) {
      delete (payload as Record<string, unknown>).name;
      await skillApi.update(editingSkill.id, payload);
      message.success('已更新技能配置');
    } else {
      await skillApi.create(payload as typeof values);
      message.success('已创建技能配置');
    }
    setModalOpen(false);
    fetchSkills();
  };

  const handleFileUpload = async (file: File) => {
    setUploading(true);
    try {
      const result = await skillApi.upload(file);
      message.success(`已导入技能: ${result.display_name}`);
      fetchSkills();
    } catch {
      message.error('文件导入失败');
    } finally {
      setUploading(false);
    }
    return false; // 阻止 antd Upload 默认行为
  };

  const showDetail = (skill: SkillConfig) => {
    setSelectedSkill(skill);
    setDetailOpen(true);
  };

  const columns: ColumnsType<SkillConfig> = [
    {
      title: '技能名称',
      dataIndex: 'display_name',
      key: 'display_name',
      width: 190,
      render: (text: string, r) => (
        <Space>
          <span
            style={{
              width: 10,
              height: 10,
              borderRadius: '50%',
              background: r.enabled ? '#5c6b4a' : '#d8d0bc',
              display: 'inline-block',
              flexShrink: 0,
            }}
          />
          <Typography.Link onClick={() => showDetail(r)}>{text}</Typography.Link>
        </Space>
      ),
    },
    {
      title: '标识符 / 触发词',
      dataIndex: 'name',
      key: 'name',
      width: 210,
      render: (t: string) => (
        <Space size={4} direction="vertical">
          <Tag style={{ marginInlineEnd: 0 }}>{t}</Tag>
          {/* 触发词是调用技能的唯一入口：需求里写 @技能名 才会注入该技能 */}
          <Typography.Text
            copyable={{ text: `@${t}`, tooltips: ['复制触发词', '已复制'] }}
            style={{ fontSize: 12 }}
          >
            @{t}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: '描述',
      dataIndex: 'description',
      key: 'description',
      ellipsis: true,
      width: 300,
    },
    {
      title: '内容',
      key: 'content',
      width: 105,
      render: (_: unknown, r: SkillConfig) =>
        r.content ? (
          <Tag color="blue" style={{ marginInlineEnd: 0 }}>
            {r.content.length} 字符
          </Tag>
        ) : (
          <Tag color="default" style={{ marginInlineEnd: 0 }}>
            无
          </Tag>
        ),
    },
    {
      title: '状态',
      key: 'enabled',
      width: 90,
      render: (_: unknown, r: SkillConfig) => (
        <Tag color={r.enabled ? 'success' : 'default'} style={{ marginInlineEnd: 0 }}>
          {r.enabled ? '启用' : '禁用'}
        </Tag>
      ),
    },
    {
      title: '更新时间',
      dataIndex: 'updated_at',
      key: 'updated_at',
      width: 170,
      render: (t: string) => dayjs(t).format('YYYY-MM-DD HH:mm'),
    },
    {
      title: '操作',
      key: 'actions',
      width: 170,
      render: (_: unknown, r: SkillConfig) =>
        isAdmin ? (
          <Space size={6}>
            <Tooltip title={r.enabled ? '禁用' : '启用'}>
              <Switch
                size="small"
                aria-label={`启用 ${r.name}`}
                checked={r.enabled}
                onChange={() => handleToggle(r)}
              />
            </Tooltip>
            <Button size="small" icon={<EditOutlined />} onClick={() => handleEdit(r)} />
            <Popconfirm title="确定删除?" onConfirm={() => handleDelete(r.id)}>
              <Button size="small" danger icon={<DeleteOutlined />} />
            </Popconfirm>
          </Space>
        ) : (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            只读
          </Typography.Text>
        ),
    },
  ];

  return (
    <>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/skills.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Skill Library · 能力沉淀</div>
          <h2 className="page-art-title">技能配置</h2>
          <p className="page-art-sub">以 SKILL.md 沉淀可复用的技艺，令智能体代代精进。</p>
        </div>
      </div>

      <Card
        title={
          <Space>
            <SettingOutlined />
            技能配置管理
          </Space>
        }
        extra={
          <Space>
            {isAdmin && (
              <Upload accept=".md" showUploadList={false} beforeUpload={handleFileUpload}>
                <Button icon={<UploadOutlined />} loading={uploading}>
                  上传 SKILL.md
                </Button>
              </Upload>
            )}
            <Button icon={<ReloadOutlined />} onClick={fetchSkills}>
              刷新
            </Button>
            {isAdmin && (
              <Button type="primary" icon={<PlusOutlined />} onClick={handleCreate}>
                新建技能
              </Button>
            )}
          </Space>
        }
      >
        <Table
          data-i18n-ignore
          dataSource={skills}
          columns={columns}
          rowKey="id"
          loading={loading}
          scroll={{ x: 1215 }}
          pagination={{ pageSize: 20 }}
        />
      </Card>

      {/* 技能详情 */}
      <Modal
        title="技能详情"
        open={detailOpen}
        onCancel={() => setDetailOpen(false)}
        footer={null}
        width={700}
      >
        {selectedSkill && (
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label="标识符">{selectedSkill.name}</Descriptions.Item>
            <Descriptions.Item label="显示名称">{selectedSkill.display_name}</Descriptions.Item>
            <Descriptions.Item label="描述">{selectedSkill.description || '-'}</Descriptions.Item>
            <Descriptions.Item label="状态">
              <Tag color={selectedSkill.enabled ? 'success' : 'default'}>
                {selectedSkill.enabled ? '启用' : '禁用'}
              </Tag>
            </Descriptions.Item>
            <Descriptions.Item label="Prompt 内容">
              {selectedSkill.content ? (
                <pre
                  style={{
                    maxHeight: 300,
                    overflow: 'auto',
                    margin: 0,
                    fontSize: 12,
                    whiteSpace: 'pre-wrap',
                    background: '#f3eee2',
                    padding: 8,
                    borderRadius: 4,
                  }}
                >
                  {selectedSkill.content.slice(0, 2000)}
                  {selectedSkill.content.length > 2000 && (
                    <div style={{ color: '#6b6455', marginTop: 4 }}>
                      ... 内容已截断 (共 {selectedSkill.content.length} 字符)
                    </div>
                  )}
                </pre>
              ) : (
                <span style={{ color: '#6b6455' }}>
                  暂无 prompt 内容，请上传 SKILL.md 文件或手动填写
                </span>
              )}
            </Descriptions.Item>
            <Descriptions.Item label="配置参数">
              <pre style={{ maxHeight: 200, overflow: 'auto', margin: 0, fontSize: 12 }}>
                {JSON.stringify(
                  // files 是资源包（可达数十万字符），详情里只报数量，不渲染内容
                  (() => {
                    const { files, ...rest } = (selectedSkill.config ?? {}) as Record<
                      string,
                      unknown
                    >;
                    return files && typeof files === 'object'
                      ? { ...rest, files: `已在库内 ${Object.keys(files).length} 个文件` }
                      : rest;
                  })(),
                  null,
                  2,
                )}
              </pre>
            </Descriptions.Item>
            <Descriptions.Item label="创建时间">
              {dayjs(selectedSkill.created_at).format('YYYY-MM-DD HH:mm:ss')}
            </Descriptions.Item>
            <Descriptions.Item label="更新时间">
              {dayjs(selectedSkill.updated_at).format('YYYY-MM-DD HH:mm:ss')}
            </Descriptions.Item>
          </Descriptions>
        )}
      </Modal>

      {/* 新建/编辑技能 */}
      <Modal
        title={editingSkill ? '编辑技能配置' : '新建技能配置'}
        open={modalOpen}
        onOk={handleSubmit}
        onCancel={() => setModalOpen(false)}
        width={700}
      >
        <Form form={form} layout="vertical">
          <Form.Item
            name="name"
            label="技能标识符"
            rules={[{ required: true, message: '请输入技能标识符' }]}
          >
            <Input placeholder="例如：code_review" disabled={!!editingSkill} />
          </Form.Item>
          <Form.Item
            name="display_name"
            label="显示名称"
            rules={[{ required: true, message: '请输入显示名称' }]}
          >
            <Input placeholder="例如：代码审查" />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input.TextArea rows={2} placeholder="技能功能描述" />
          </Form.Item>
          <Form.Item name="enabled" label="启用状态" valuePropName="checked">
            <Switch aria-label="启用状态" />
          </Form.Item>
          <Form.Item name="content" label="Prompt 内容（Markdown）">
            <Input.TextArea
              rows={8}
              placeholder="# 技能名称\n\n技能的系统提示词内容，将注入到 LLM 的 system prompt 中..."
            />
          </Form.Item>
          <Form.Item
            name="agent_types_pick"
            label="适用智能体"
            extra="勾选后该技能只会注入这些角色；全不勾=通用技能（所有角色都可见，需 @技能名 触发）"
          >
            <Select
              mode="multiple"
              allowClear
              aria-label="适用智能体"
              placeholder="不选表示通用"
              options={AGENT_ROLES}
            />
          </Form.Item>
          <Form.Item
            name="core_for_pick"
            label="作为核心技能（无需 @ 也注入）"
            extra="勾选后该角色的每次调用都会带上本技能正文；留空则由后端内置默认表兜底"
          >
            <Select
              mode="multiple"
              allowClear
              aria-label="核心技能角色"
              placeholder="留空=不是任何角色的核心技能"
              options={AGENT_ROLES}
            />
          </Form.Item>
          <Form.Item
            name="config"
            label="其他配置参数（JSON）"
            getValueFromEvent={(e: React.ChangeEvent<HTMLTextAreaElement>) => {
              try {
                return JSON.parse(e.target.value);
              } catch {
                return e.target.value;
              }
            }}
          >
            <Input.TextArea rows={2} placeholder='{"triggers": ["写方案"]}' />
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}
