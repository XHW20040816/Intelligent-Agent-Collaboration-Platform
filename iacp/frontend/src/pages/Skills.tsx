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

export default function Skills() {
  const [skills, setSkills] = useState<SkillConfig[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [editingSkill, setEditingSkill] = useState<SkillConfig | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);
  const [selectedSkill, setSelectedSkill] = useState<SkillConfig | null>(null);
  const [uploading, setUploading] = useState(false);
  const [form] = Form.useForm();
  const { message } = App.useApp();
  const isAdmin = tokenStore.getUser()?.role === 'admin';

  const fetchSkills = useCallback(() => {
    setLoading(true);
    skillApi
      .list()
      .then(setSkills)
      .catch(console.error)
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    fetchSkills();
  }, [fetchSkills]);

  const handleCreate = () => {
    setEditingSkill(null);
    form.resetFields();
    form.setFieldsValue({ enabled: true, config: {} });
    setModalOpen(true);
  };

  const handleEdit = (skill: SkillConfig) => {
    setEditingSkill(skill);
    form.setFieldsValue({
      name: skill.name,
      display_name: skill.display_name,
      description: skill.description,
      enabled: skill.enabled,
      content: skill.content,
      config: skill.config,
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
    if (editingSkill) {
      const rest = { ...values };
      delete (rest as Record<string, unknown>).name;
      await skillApi.update(editingSkill.id, rest);
      message.success('已更新技能配置');
    } else {
      await skillApi.create(values);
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
              background: r.enabled ? '#7d8f69' : '#d8d0bc',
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
                    <div style={{ color: '#8f8677', marginTop: 4 }}>
                      ... 内容已截断 (共 {selectedSkill.content.length} 字符)
                    </div>
                  )}
                </pre>
              ) : (
                <span style={{ color: '#8f8677' }}>
                  暂无 prompt 内容，请上传 SKILL.md 文件或手动填写
                </span>
              )}
            </Descriptions.Item>
            <Descriptions.Item label="配置参数">
              <pre style={{ maxHeight: 200, overflow: 'auto', margin: 0, fontSize: 12 }}>
                {JSON.stringify(selectedSkill.config, null, 2)}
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
            name="config"
            label="配置参数（JSON）"
            getValueFromEvent={(e: React.ChangeEvent<HTMLTextAreaElement>) => {
              try {
                return JSON.parse(e.target.value);
              } catch {
                return e.target.value;
              }
            }}
          >
            <Input.TextArea rows={3} placeholder='{"key": "value"}' />
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}
