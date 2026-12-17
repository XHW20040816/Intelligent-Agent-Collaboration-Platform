import { useEffect, useState } from 'react';
import { Card, Empty, Space, Spin, Tag, Tooltip, Typography } from 'antd';
import { ReloadOutlined, TeamOutlined } from '@ant-design/icons';
import dayjs from 'dayjs';
import { messageApi } from '../api';
import type { AgentGroup, AgentGroupDetail, GroupMessage } from '../types';

const GROUP_STATUS: Record<string, { text: string; color: string }> = {
  forming: { text: '建群中', color: 'gold' },
  negotiating: { text: '协商中', color: 'processing' },
  formed: { text: '已成团', color: 'success' },
  closed: { text: '已结束', color: 'default' },
};

const LEVEL_STATUS: Record<string, { text: string; color: string }> = {
  formed: { text: '协商定团', color: 'success' },
  fallback: { text: '含回退', color: 'warning' },
  interrupted: { text: '已中断', color: 'default' },
};

const MEMBER_STATUS: Record<string, string> = {
  invited: '待表态',
  joined: '已入群',
  declined: '不参与',
  silent: '未响应',
  left: '已退出',
};

const SPEAK_COLORS: Record<string, string> = {
  JOIN: 'green',
  DECLINE: 'default',
  LEAVE: 'default',
  PROPOSE: 'geekblue',
  CHAT: 'blue',
  CONFIRM: 'cyan',
  REJECT: 'red',
  COMMIT: 'purple',
  GROUP_CREATE: 'gold',
  REQUEST_HELP: 'volcano',
  INFORM: 'default',
};

const CONSENSUS_TEXT: Record<string, string> = {
  full: '全员确认',
  partial: '部分确认',
  unconfirmed: '未经确认',
};

function statusOf(map: Record<string, { text: string; color: string }>, key: string) {
  return map[key] || { text: key, color: 'default' };
}

/** 议题：群主发出的本层待认领节点 */
function TopicCard({ message }: { message: GroupMessage }) {
  const content = message.content as unknown as {
    level?: number;
    nodes?: { node_id: string; description: string; requested_type?: string }[];
  };
  return (
    <Card
      size="small"
      style={{ maxWidth: 620, margin: '0 auto', background: '#fbf7ee', borderColor: '#e3d6bd' }}
      data-testid="group-topic"
    >
      <Space size={8} wrap>
        <Tag color="gold">{message.performative === 'GROUP_CREATE' ? '建群' : '新议题'}</Tag>
        <Typography.Text strong style={{ fontSize: 13 }}>
          {`第 ${(content.level ?? 0) + 1} 层 · 待认领节点`}
        </Typography.Text>
      </Space>
      <div style={{ marginTop: 8 }}>
        {(content.nodes || []).map((node) => (
          <div key={node.node_id} style={{ fontSize: 12, marginBottom: 4 }}>
            <Typography.Text code>{node.node_id}</Typography.Text> {node.description}
            {node.requested_type ? (
              <Typography.Text type="secondary" style={{ fontSize: 11, marginLeft: 6 }}>
                （建议类型 {node.requested_type}）
              </Typography.Text>
            ) : null}
          </div>
        ))}
      </div>
    </Card>
  );
}

function CommitCard({ message }: { message: GroupMessage }) {
  const content = message.content as unknown as {
    level?: number;
    assignments?: Record<string, { agent_name: string; contested?: boolean }>;
  };
  return (
    <Card
      size="small"
      style={{ maxWidth: 620, margin: '0 auto', borderColor: '#d9c7a7' }}
      data-testid="group-commit"
    >
      <Tag color="purple">分工草案</Tag>
      <Typography.Text strong style={{ fontSize: 13 }}>
        {`第 ${(content.level ?? 0) + 1} 层`}
      </Typography.Text>
      <div style={{ marginTop: 8 }}>
        {Object.entries(content.assignments || {}).map(([nodeId, item]) => (
          <div key={nodeId} style={{ fontSize: 12, marginBottom: 4 }}>
            <Typography.Text code>{nodeId}</Typography.Text> →{' '}
            <Typography.Text strong>{item.agent_name}</Typography.Text>
            {item.contested ? (
              <Tag color="warning" style={{ marginLeft: 6, fontSize: 11 }}>
                多人认领
              </Tag>
            ) : null}
          </div>
        ))}
      </div>
    </Card>
  );
}

/** 群内求助：某节点执行失败，群主在群里找人以接手 */
function HelpCard({ message }: { message: GroupMessage }) {
  const content = message.content as unknown as {
    node?: { node_id?: string; description?: string };
    failed_agent?: string;
    reason?: string;
  };
  return (
    <Card
      size="small"
      style={{ maxWidth: 620, margin: '0 auto', borderColor: '#e8b4a0', background: '#fdf3ee' }}
      data-testid="group-help"
    >
      <Space size={8} wrap>
        <Tag color="volcano">群内求助</Tag>
        <Typography.Text strong style={{ fontSize: 13 }}>
          节点 {content.node?.node_id ?? ''} 执行失败，寻找接手人
        </Typography.Text>
      </Space>
      {content.node?.description && (
        <div style={{ fontSize: 12, marginTop: 6 }}>{content.node.description}</div>
      )}
      {content.failed_agent && (
        <div style={{ fontSize: 12, marginTop: 4 }}>
          原执行者：<Typography.Text strong>{content.failed_agent}</Typography.Text>
        </div>
      )}
      {content.reason && (
        <Typography.Text type="secondary" style={{ fontSize: 11, display: 'block', marginTop: 4 }}>
          失败原因：{content.reason}
        </Typography.Text>
      )}
    </Card>
  );
}

/** 成员发言：左侧气泡，附带认领明细 */
function SpeakBubble({ message }: { message: GroupMessage }) {
  const content = message.content as unknown as {
    action?: string;
    text?: string;
    claims?: { node_id: string; confidence: number; reason?: string }[];
    yields?: string[];
  };
  const mine = message.sender_type === 'orchestrator';
  const color = SPEAK_COLORS[message.performative] || 'default';
  return (
    <div
      style={{ display: 'flex', flexDirection: mine ? 'row-reverse' : 'row', gap: 8 }}
      data-testid="group-speak"
    >
      <div
        style={{
          width: 32,
          height: 32,
          borderRadius: 12,
          flex: 'none',
          background: '#c9a97c',
          color: '#fff',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          fontSize: 13,
          fontWeight: 600,
        }}
      >
        {(message.sender_name || '?').slice(0, 1)}
      </div>
      <div style={{ maxWidth: '78%' }}>
        <Space size={6} style={{ fontSize: 11, color: '#6b6455' }}>
          <Typography.Text strong style={{ fontSize: 12 }}>
            {message.sender_name}
          </Typography.Text>
          {message.sender_type ? (
            <Tag style={{ fontSize: 10, lineHeight: '16px', margin: 0 }}>{message.sender_type}</Tag>
          ) : null}
          <Tag color={color} style={{ fontSize: 10, lineHeight: '16px', margin: 0 }}>
            {message.performative}
          </Tag>
          <span>{`第 ${message.round} 轮`}</span>
        </Space>
        <div
          style={{
            background: mine ? '#efe3cc' : '#fff',
            border: '1px solid #e3d6bd',
            borderRadius: 8,
            padding: '8px 12px',
            marginTop: 2,
            fontSize: 13,
          }}
        >
          {content.text ? (
            <span data-i18n-ignore>{content.text}</span>
          ) : (
            <Typography.Text type="secondary">（无文字说明）</Typography.Text>
          )}
          {(content.claims ?? []).length > 0 && (
            <div style={{ marginTop: 6 }}>
              {content.claims?.map((claim) => (
                <Tag key={claim.node_id} color="geekblue" style={{ fontSize: 11, marginBottom: 4 }}>
                  认领 {claim.node_id} · 信心 {Math.round((claim.confidence || 0) * 100)}%
                  {claim.reason ? ` · ${claim.reason}` : ''}
                </Tag>
              ))}
            </div>
          )}
          {(content.yields ?? []).length > 0 && (
            <div style={{ marginTop: 6 }}>
              {content.yields?.map((nodeId) => (
                <Tag key={nodeId} style={{ fontSize: 11, marginBottom: 4 }}>
                  让出 {nodeId}
                </Tag>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

function ChatMessage({ message }: { message: GroupMessage }) {
  const kind = (message.content as unknown as { kind?: string }).kind;
  if (kind === 'topic') return <TopicCard message={message} />;
  if (kind === 'commit') return <CommitCard message={message} />;
  if (kind === 'help') return <HelpCard message={message} />;
  if (kind === 'note') {
    return (
      <Typography.Text
        type="secondary"
        style={{ fontSize: 12, display: 'block', textAlign: 'center' }}
      >
        {String((message.content as unknown as { text?: string }).text || '')}
      </Typography.Text>
    );
  }
  if (kind === 'speak') return <SpeakBubble message={message} />;
  return (
    <pre style={{ fontSize: 12, background: '#f3eee2', padding: 8, borderRadius: 4, margin: 0 }}>
      {JSON.stringify(message.content, null, 2)}
    </pre>
  );
}

/** 群公约面板：逐层的分工、共识程度与回退标注 */
function CharterPanel({ group }: { group: AgentGroupDetail }) {
  return (
    <Card
      size="small"
      title="群公约"
      styles={{ body: { paddingTop: 8 } }}
      data-testid="group-charter"
    >
      {group.levels.length === 0 && (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          尚未完成任何一层的协商
        </Typography.Text>
      )}
      {group.levels.map((level) => {
        const tag = statusOf(LEVEL_STATUS, level.status);
        return (
          <div key={level.level} style={{ marginBottom: 12 }}>
            <Space size={6} wrap>
              <Typography.Text strong style={{ fontSize: 13 }}>
                {`第 ${level.level + 1} 层`}
              </Typography.Text>
              <Tag color={tag.color} style={{ fontSize: 11, margin: 0 }}>
                {tag.text}
              </Tag>
              <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                {CONSENSUS_TEXT[level.consensus] || level.consensus} · {level.rounds || 0} 轮 ·{' '}
                {level.llm_calls || 0} 次模型调用
              </Typography.Text>
            </Space>
            {Object.entries(level.assignments || {}).map(([nodeId, item]) => (
              <div key={nodeId} style={{ fontSize: 12, marginTop: 4 }}>
                <Typography.Text code>{nodeId}</Typography.Text>{' '}
                {item.agent_id
                  ? group.members.find((m) => m.agent_id === item.agent_id)?.agent_name ||
                    item.agent_id
                  : '未绑定'}
                {item.source === 'fallback' && (
                  <Tag color="warning" style={{ fontSize: 10, lineHeight: '16px', marginLeft: 6 }}>
                    回退授标
                  </Tag>
                )}
              </div>
            ))}
            {level.reason ? (
              <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                原因：{level.reason}
              </Typography.Text>
            ) : null}
          </div>
        );
      })}
      {(group.help ?? []).map((item) => {
        const nameOf = (id: string | null) =>
          id ? group.members.find((m) => m.agent_id === id)?.agent_name || id : '无人';
        return (
          <div
            key={`help-${item.round}`}
            style={{ marginBottom: 10 }}
            data-testid="group-help-record"
          >
            <Space size={6} wrap>
              <Tag color="volcano" style={{ fontSize: 11, margin: 0 }}>
                群内求助
              </Tag>
              <Typography.Text style={{ fontSize: 12 }}>
                节点 <Typography.Text code>{item.node_id}</Typography.Text>
              </Typography.Text>
            </Space>
            <div style={{ fontSize: 12, marginTop: 4 }}>
              原执行者 {nameOf(item.failed_agent)} 失败 → 询问 {item.asked.length} 人，{' '}
              {item.willing.length} 人愿意 →{' '}
              <Typography.Text strong>
                {item.helper ? `${nameOf(item.helper)} 接手` : '无人接手，转自愈链路'}
              </Typography.Text>
            </div>
          </div>
        );
      })}
    </Card>
  );
}

export default function GroupChat() {
  const [groups, setGroups] = useState<AgentGroup[]>([]);
  const [selectedId, setSelectedId] = useState<string>('');
  const [detail, setDetail] = useState<AgentGroupDetail | null>(null);
  const [loading, setLoading] = useState(false);

  const loadGroups = async () => {
    try {
      const data: AgentGroup[] = await messageApi.groups();
      setGroups(data);
    } catch {
      setGroups([]);
    }
  };

  const loadDetail = async (groupId: string, quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      setDetail(await messageApi.group(groupId));
    } catch {
      setDetail(null);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadGroups();
  }, []);

  useEffect(() => {
    if (!selectedId) return;
    loadDetail(selectedId);
  }, [selectedId]);

  // 协商进行中时轮询刷新；群结束或成团后停止，避免无谓请求
  const active = detail && (detail.status === 'negotiating' || detail.status === 'forming');
  useEffect(() => {
    if (!active || !selectedId) return;
    const timer = window.setInterval(() => {
      loadDetail(selectedId, true);
      loadGroups();
    }, 4000);
    return () => window.clearInterval(timer);
  }, [active, selectedId]);

  // 首次拿到群列表时默认选中最新的一群
  useEffect(() => {
    if (!selectedId && groups.length > 0) setSelectedId(groups[0].id);
  }, [groups, selectedId]);

  return (
    <div data-testid="group-chat">
      <div style={{ display: 'flex', gap: 12, alignItems: 'stretch', minHeight: 480 }}>
        <Card
          size="small"
          title={
            <Space>
              <TeamOutlined />
              <span>群列表</span>
            </Space>
          }
          extra={
            <Tooltip title="刷新">
              <ReloadOutlined onClick={() => loadGroups()} style={{ cursor: 'pointer' }} />
            </Tooltip>
          }
          style={{ width: 290, flex: 'none' }}
          styles={{ body: { padding: 8, maxHeight: 560, overflow: 'auto' } }}
        >
          {groups.length === 0 && <Empty description="暂无群聊" style={{ marginTop: 40 }} />}
          {groups.map((group) => {
            const tag = statusOf(GROUP_STATUS, group.status);
            const selected = group.id === selectedId;
            return (
              <div
                key={group.id}
                onClick={() => setSelectedId(group.id)}
                style={{
                  padding: '8px 10px',
                  borderRadius: 8,
                  cursor: 'pointer',
                  marginBottom: 4,
                  background: selected ? '#efe3cc' : 'transparent',
                }}
              >
                <Space size={6} wrap>
                  <Typography.Text strong style={{ fontSize: 13 }}>
                    任务 {group.task_id.slice(0, 8)}
                  </Typography.Text>
                  <Tag color={tag.color} style={{ fontSize: 10, lineHeight: '16px', margin: 0 }}>
                    {tag.text}
                  </Tag>
                </Space>
                <Typography.Text type="secondary" style={{ fontSize: 11, display: 'block' }}>
                  {`${group.members.length} 位成员 · 第 ${group.round} 轮`}
                  {group.fallback_levels > 0 ? ` · ${group.fallback_levels} 层回退` : ''}
                </Typography.Text>
              </div>
            );
          })}
        </Card>

        <Card
          size="small"
          style={{ flex: 1, minWidth: 0 }}
          styles={{ body: { height: 560, overflowY: 'auto', padding: 16 } }}
        >
          <Spin spinning={loading}>
            {!detail && <Empty description="选择左侧群聊查看协商过程" style={{ marginTop: 120 }} />}
            {detail && detail.messages.length === 0 && (
              <Empty description="群聊记录为空" style={{ marginTop: 120 }} />
            )}
            <Space direction="vertical" size={14} style={{ width: '100%' }}>
              {detail?.messages.map((message) => (
                <div key={message.id}>
                  <ChatMessage message={message} />
                  <Typography.Text
                    type="secondary"
                    style={{ fontSize: 10, display: 'block', textAlign: 'center', marginTop: 2 }}
                  >
                    {dayjs(message.timestamp).format('HH:mm:ss')}
                  </Typography.Text>
                </div>
              ))}
            </Space>
          </Spin>
        </Card>

        <Card
          size="small"
          title="成员"
          style={{ width: 270, flex: 'none' }}
          styles={{ body: { padding: 8 } }}
        >
          {(detail?.members || []).map((member) => (
            <div key={member.agent_id} style={{ padding: '6px 8px', fontSize: 12 }}>
              <Typography.Text strong>{member.agent_name}</Typography.Text>
              <Tag style={{ fontSize: 10, lineHeight: '16px', marginLeft: 4 }}>
                {member.agent_type}
              </Tag>
              <div>
                <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                  {MEMBER_STATUS[member.status] || member.status} · 发言 {member.speaks} 次
                </Typography.Text>
              </div>
            </div>
          ))}
          {detail && (
            <div style={{ marginTop: 8 }}>
              <CharterPanel group={detail} />
            </div>
          )}
        </Card>
      </div>
    </div>
  );
}
