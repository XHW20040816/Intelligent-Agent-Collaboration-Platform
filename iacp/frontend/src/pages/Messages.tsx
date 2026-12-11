import { useEffect, useState } from 'react';
import { Card, Table, Tag, Input, Space, Typography, Modal, Button, App, Segmented } from 'antd';
import {
  ReloadOutlined,
  SearchOutlined,
  ArrowRightOutlined,
  CopyOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import dayjs from 'dayjs';
import { fetchAllPages, messageApi } from '../api';
import type { Message } from '../types';
import GroupChat from '../components/GroupChat';

const PERFORMATIVE_COLORS: Record<string, string> = {
  REQUEST: 'blue',
  INFORM: 'green',
  QUERY: 'purple',
  CONFIRM: 'cyan',
  REJECT: 'red',
  SUBSCRIBE: 'orange',
  PROPOSE: 'geekblue',
  CANCEL: 'default',
  // 动态成团（IM 群聊协商）
  GROUP_CREATE: 'gold',
  GROUP_INVITE: 'gold',
  JOIN: 'green',
  DECLINE: 'default',
  LEAVE: 'default',
  CHAT: 'blue',
  COMMIT: 'purple',
  REQUEST_HELP: 'volcano',
};

/** 提取内容预览文本 */
function contentPreview(content: Record<string, unknown>): string {
  if (!content) return '';
  for (const key of ['description', 'error', 'result', 'code', 'task', 'raw_response']) {
    const val = content[key];
    if (typeof val === 'string') return val.slice(0, 120);
  }
  const s = JSON.stringify(content);
  return s.length > 120 ? s.slice(0, 120) + '...' : s;
}

/** 格式化内容展示：代码块用 code-card，其他用 pre */
function formatContent(content: Record<string, unknown>): React.ReactNode {
  if (!content) return <Typography.Text type="secondary">无内容</Typography.Text>;
  const codeKeys = ['code', 'tests', 'raw_response', 'result'];
  for (const key of codeKeys) {
    const val = content[key];
    if (typeof val === 'string' && val.length > 40) {
      return (
        <div className="code-card" style={{ maxHeight: 400, fontSize: 12 }}>
          <pre>{val}</pre>
        </div>
      );
    }
  }
  return (
    <pre
      style={{
        fontSize: 12,
        maxHeight: 400,
        overflow: 'auto',
        background: '#f3eee2',
        padding: 12,
        borderRadius: 4,
        margin: 0,
      }}
    >
      {JSON.stringify(content, null, 2)}
    </pre>
  );
}

export default function MessagesPage() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [loading, setLoading] = useState(false);
  const [sessionFilter, setSessionFilter] = useState('');
  const [selectedMsg, setSelectedMsg] = useState<Message | null>(null);
  const [expandedRows, setExpandedRows] = useState<string[]>([]);
  // 群聊：按任务查看 IM 式动态成团的协商过程；列表：逐条消息表格
  const [view, setView] = useState<string>('列表');
  const { message: appMessage } = App.useApp();

  const fetchMessages = async (sessionId?: string) => {
    setLoading(true);
    try {
      // 后端按页返回数组、没有 total：逐页拉全，避免只看得到最近 50 条
      const data = await fetchAllPages<Message>((page, size) =>
        messageApi.list(sessionId || undefined, page, size),
      );
      setMessages(data);
    } catch {
      setMessages([]);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchMessages();
  }, []);

  const handleFilter = () => {
    const s = sessionFilter.trim();
    if (!s) {
      fetchMessages();
      return;
    }
    fetchMessages(s);
  };

  const filterBySession = (sessionId: string) => {
    setSessionFilter(sessionId);
    fetchMessages(sessionId);
  };

  const columns: ColumnsType<Message> = [
    {
      title: '时间',
      dataIndex: 'timestamp',
      key: 'timestamp',
      width: 155,
      sorter: (a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime(),
      defaultSortOrder: 'descend',
      render: (v: string) => (
        <Typography.Text style={{ fontSize: 12, color: '#6b6455' }}>
          {dayjs(v).format('MM-DD HH:mm:ss')}
        </Typography.Text>
      ),
    },
    {
      title: '类型',
      dataIndex: 'performative',
      key: 'performative',
      width: 90,
      filters: Object.keys(PERFORMATIVE_COLORS).map((p) => ({ text: p, value: p })),
      onFilter: (value, record) => record.performative === value,
      render: (p: string) => <Tag color={PERFORMATIVE_COLORS[p] || 'default'}>{p}</Tag>,
    },
    {
      title: '通信路径',
      key: 'path',
      width: 240,
      render: (_, r: Message) => {
        const senderLabel = r.sender_id.includes('orchestrator')
          ? '编排器'
          : r.sender_id.includes('llm:')
            ? r.sender_id
            : r.sender_id.slice(0, 14);
        const receiverLabel = r.receiver_id.includes('orchestrator')
          ? '编排器'
          : r.receiver_id.includes('llm:')
            ? r.receiver_id
            : r.receiver_id.slice(0, 14);
        return (
          <Space size={4}>
            <Typography.Text code style={{ fontSize: 11 }} ellipsis={{ tooltip: r.sender_id }}>
              {senderLabel}
            </Typography.Text>
            <ArrowRightOutlined style={{ color: '#8a6540', fontSize: 11 }} />
            <Typography.Text code style={{ fontSize: 11 }} ellipsis={{ tooltip: r.receiver_id }}>
              {receiverLabel}
            </Typography.Text>
          </Space>
        );
      },
    },
    {
      title: '内容',
      dataIndex: 'content',
      key: 'content',
      ellipsis: true,
      render: (c: Record<string, unknown>) => (
        <Typography.Text style={{ fontSize: 12, color: '#5c564a' }}>
          {contentPreview(c)}
        </Typography.Text>
      ),
    },
  ];

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/messages.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Message Log · 智能体通信</div>
          <h2 className="page-art-title">消息日志</h2>
          <p className="page-art-sub">
            记录智能体之间的每一次通信路径与内容，如信使般传递意图与结果。
          </p>
        </div>
      </div>

      <Space style={{ marginBottom: 16 }} wrap>
        <Segmented
          value={view}
          onChange={(value) => setView(String(value))}
          options={['列表', '群聊']}
          aria-label="消息视图"
        />
        <Button icon={<ReloadOutlined />} onClick={() => fetchMessages()} loading={loading}>
          刷新
        </Button>
        <Space.Compact>
          <Input
            placeholder="按 Session ID 过滤..."
            value={sessionFilter}
            onChange={(e) => setSessionFilter(e.target.value)}
            onPressEnter={handleFilter}
            style={{ width: 260 }}
            allowClear
            onClear={() => fetchMessages()}
          />
          <Button icon={<SearchOutlined />} onClick={handleFilter}>
            过滤
          </Button>
        </Space.Compact>
        <Typography.Text type="secondary" style={{ fontSize: 13 }}>
          共 {messages.length} 条消息
        </Typography.Text>
      </Space>

      {view === '群聊' ? (
        <GroupChat />
      ) : (
        <Card size="small" styles={{ body: { padding: 0 } }}>
          <Table
            data-i18n-ignore
            dataSource={messages}
            columns={columns}
            rowKey={(r) => r.id}
            loading={loading}
            pagination={{
              pageSize: 25,
              size: 'small',
              showSizeChanger: true,
              showTotal: (t) => `共 ${t} 条`,
            }}
            size="small"
            scroll={{ x: 750 }}
            onRow={(record) => ({
              onClick: () => {
                setExpandedRows((prev) =>
                  prev.includes(record.id)
                    ? prev.filter((id) => id !== record.id)
                    : [...prev, record.id],
                );
              },
              style: { cursor: 'pointer' },
            })}
            expandable={{
              expandedRowKeys: expandedRows,
              onExpandedRowsChange: (keys) => setExpandedRows(keys as string[]),
              expandedRowRender: (record) => (
                <div style={{ padding: '8px 0' }}>
                  <Space size={8} wrap style={{ marginBottom: 8 }}>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      Session:
                    </Typography.Text>
                    <Tag
                      color="blue"
                      style={{ cursor: 'pointer' }}
                      onClick={() => filterBySession(record.session_id)}
                    >
                      {record.session_id.slice(0, 16)}...
                    </Tag>
                    <Button
                      type="link"
                      size="small"
                      icon={<CopyOutlined />}
                      onClick={(e) => {
                        e.stopPropagation();
                        navigator.clipboard.writeText(JSON.stringify(record.content, null, 2));
                        appMessage.success('已复制');
                      }}
                    >
                      复制内容
                    </Button>
                  </Space>
                  {formatContent(record.content)}
                </div>
              ),
              rowExpandable: () => true,
              expandIcon: () => null,
            }}
          />
        </Card>
      )}

      <Modal
        title="消息详情"
        open={!!selectedMsg}
        onCancel={() => setSelectedMsg(null)}
        footer={null}
        width={750}
      >
        {/* 消息详情弹窗当前没有触发入口（全文件未调用 setSelectedMsg(record)），
            属于不可达的预留 UI，无测试路径可覆盖，故忽略该段覆盖率统计 */}
        {/* v8 ignore start */}
        {selectedMsg && (
          <Space direction="vertical" size="middle" style={{ width: '100%' }}>
            <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap' }}>
              <div>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  Message ID
                </Typography.Text>
                <br />
                <Typography.Text code style={{ fontSize: 12 }}>
                  {selectedMsg.msg_id}
                </Typography.Text>
              </div>
              <div>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  时间
                </Typography.Text>
                <br />
                <Typography.Text style={{ fontSize: 13 }}>
                  {dayjs(selectedMsg.timestamp).format('YYYY-MM-DD HH:mm:ss')}
                </Typography.Text>
              </div>
              <div>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  类型
                </Typography.Text>
                <br />
                <Tag color={PERFORMATIVE_COLORS[selectedMsg.performative]}>
                  {selectedMsg.performative}
                </Tag>
              </div>
              {selectedMsg.in_reply_to && (
                <div>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    回复
                  </Typography.Text>
                  <br />
                  <Typography.Text code style={{ fontSize: 11 }}>
                    {selectedMsg.in_reply_to.slice(0, 20)}...
                  </Typography.Text>
                </div>
              )}
            </div>

            <Card size="small" title="通信路径">
              <Space>
                <Typography.Text code>{selectedMsg.sender_id}</Typography.Text>
                <ArrowRightOutlined style={{ color: '#8a6540' }} />
                <Typography.Text code>{selectedMsg.receiver_id}</Typography.Text>
              </Space>
            </Card>

            <Card size="small" title="内容">
              {formatContent(selectedMsg.content)}
            </Card>
          </Space>
        )}
        {/* v8 ignore stop */}
      </Modal>
    </div>
  );
}
