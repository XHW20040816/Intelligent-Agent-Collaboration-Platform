import { useEffect, useState, useCallback } from 'react';
import {
  Card,
  Table,
  Tag,
  Button,
  Space,
  Modal,
  Typography,
  Popconfirm,
  App,
  Descriptions,
} from 'antd';
import { ReloadOutlined, DeleteOutlined, EyeOutlined } from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import { fetchAllPages, intentApi } from '../api';
import type { Intent } from '../types';

const INTENT_TYPE_LABELS: Record<string, string> = {
  code_generation: '代码生成',
  code_review: '代码审查',
  test_generation: '测试生成',
  doc_generation: '文档生成',
  full_cycle: '全流程',
};

export default function IntentManage() {
  const [intents, setIntents] = useState<Intent[]>([]);
  const [loading, setLoading] = useState(false);
  const [detailOpen, setDetailOpen] = useState(false);
  const [selected, setSelected] = useState<Intent | null>(null);
  const { message } = App.useApp();

  const fetchIntents = useCallback(() => {
    setLoading(true);
    fetchAllPages<Intent>((page, size) => intentApi.list(page, size))
      .then(setIntents)
      .catch(() => message.error('加载意图列表失败'))
      .finally(() => setLoading(false));
  }, [message]);

  useEffect(() => {
    fetchIntents();
  }, [fetchIntents]);

  const handleDelete = async (id: string) => {
    try {
      await intentApi.delete(id);
      message.success('意图已删除');
      setIntents((prev) => prev.filter((i) => i.id !== id));
    } catch {
      message.error('删除失败，请确认后端服务已启动');
    }
  };

  const showDetail = (intent: Intent) => {
    setSelected(intent);
    setDetailOpen(true);
  };

  const columns: ColumnsType<Intent> = [
    {
      title: '用户输入',
      dataIndex: 'user_input',
      key: 'user_input',
      ellipsis: true,
      width: 300,
    },
    {
      title: '关联项目',
      key: 'project_id',
      width: 120,
      render: (_: unknown, r: Intent) =>
        r.project_id ? <Tag color="green">已关联</Tag> : <Tag>未关联</Tag>,
    },
    {
      title: '意图类型',
      key: 'intent_type',
      width: 110,
      render: (_: unknown, r: Intent) => (
        <Tag color="blue">
          {INTENT_TYPE_LABELS[r.parsed?.intent_type || ''] || r.parsed?.intent_type || '-'}
        </Tag>
      ),
    },
    {
      title: '置信度',
      key: 'confidence',
      width: 90,
      render: (_: unknown, r: Intent) => {
        const c = r.parsed?.confidence;
        if (c == null) return '-';
        const pct = Math.round(c * 100);
        return <Tag color={pct >= 80 ? 'green' : pct >= 50 ? 'orange' : 'red'}>{pct}%</Tag>;
      },
    },
    {
      title: '子任务数',
      key: 'subtask_count',
      width: 90,
      render: (_: unknown, r: Intent) => r.parsed?.subtasks?.length ?? '-',
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 80,
      render: (s: string) => <Tag>{s}</Tag>,
    },
    {
      title: '提交时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 170,
      render: (t: string) => dayjs(t).format('YYYY-MM-DD HH:mm:ss'),
    },
    {
      title: '操作',
      key: 'actions',
      width: 130,
      render: (_: unknown, r: Intent) => (
        <Space>
          <Button type="link" size="small" icon={<EyeOutlined />} onClick={() => showDetail(r)}>
            详情
          </Button>
          <Popconfirm
            title="确定删除此意图？关联的任务和消息也将一并删除。"
            onConfirm={() => handleDelete(r.id)}
          >
            <Button type="link" size="small" danger icon={<DeleteOutlined />}>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/intent-manage.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Intent Archive · 神谕卷宗</div>
          <h2 className="page-art-title">意图管理</h2>
          <p className="page-art-sub">
            沿圣路回望每一道陈情——检索、审阅、归档，如祭司整理神谕刻板。
          </p>
        </div>
      </div>
      <Card
        title="意图管理"
        extra={
          <Button icon={<ReloadOutlined />} onClick={fetchIntents} loading={loading}>
            刷新
          </Button>
        }
      >
        <Table
          data-i18n-ignore
          dataSource={intents}
          columns={columns}
          rowKey="id"
          loading={loading}
          pagination={{ pageSize: 20, showTotal: (total) => `共 ${total} 条意图` }}
        />
      </Card>

      <Modal
        title="意图详情"
        open={detailOpen}
        onCancel={() => setDetailOpen(false)}
        footer={null}
        width={750}
      >
        {selected && (
          <>
            <Descriptions column={2} bordered size="small" style={{ marginBottom: 16 }}>
              <Descriptions.Item label="ID">{selected.id}</Descriptions.Item>
              <Descriptions.Item label="状态">
                <Tag>{selected.status}</Tag>
              </Descriptions.Item>
              <Descriptions.Item label="意图类型">
                <Tag color="blue">
                  {INTENT_TYPE_LABELS[selected.parsed?.intent_type || ''] ||
                    selected.parsed?.intent_type ||
                    '-'}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label="置信度">
                {selected.parsed?.confidence != null
                  ? `${Math.round(selected.parsed.confidence * 100)}%`
                  : '-'}
              </Descriptions.Item>
              <Descriptions.Item label="目标" span={2}>
                {selected.parsed?.target_description || '-'}
              </Descriptions.Item>
              {selected.parsed?.constraints?.language && (
                <Descriptions.Item label="语言">
                  <Tag>{selected.parsed.constraints.language}</Tag>
                </Descriptions.Item>
              )}
              {selected.parsed?.constraints?.framework && (
                <Descriptions.Item label="框架">
                  <Tag color="blue">{selected.parsed.constraints.framework}</Tag>
                </Descriptions.Item>
              )}
              <Descriptions.Item label="提交时间" span={2}>
                {dayjs(selected.created_at).format('YYYY-MM-DD HH:mm:ss')}
              </Descriptions.Item>
            </Descriptions>

            <Typography.Title level={5}>用户输入</Typography.Title>
            <pre
              style={{
                background: '#f3eee2',
                padding: 12,
                borderRadius: 6,
                whiteSpace: 'pre-wrap',
                fontSize: 13,
              }}
            >
              {selected.user_input}
            </pre>

            {selected.parsed?.subtasks && selected.parsed.subtasks.length > 0 && (
              <>
                <Typography.Title level={5} style={{ marginTop: 16 }}>
                  子任务拆分
                </Typography.Title>
                <Table
                  data-i18n-ignore
                  dataSource={selected.parsed.subtasks}
                  rowKey="node_id"
                  size="small"
                  pagination={false}
                  columns={[
                    { title: '编号', dataIndex: 'node_id', width: 60 },
                    {
                      title: 'Agent',
                      dataIndex: 'agent_type',
                      width: 120,
                      render: (t: string) => <Tag color="purple">{t}</Tag>,
                    },
                    { title: '描述', dataIndex: 'description' },
                    {
                      title: '依赖',
                      dataIndex: 'dependencies',
                      width: 100,
                      render: (deps: string[]) => (deps?.length ? deps.join(', ') : '-'),
                    },
                  ]}
                />
              </>
            )}
          </>
        )}
      </Modal>
    </>
  );
}
