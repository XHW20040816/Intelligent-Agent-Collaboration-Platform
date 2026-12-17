import { useEffect, useState } from 'react';
import { Row, Col, Card, Statistic, Typography, Tag, List, Spin } from 'antd';
import { agentApi, intentApi, taskApi, projectApi } from '../api';
import type { Agent, Intent, Task, SubTask, Project } from '../types';

const AGENT_MODEL_MAP: Record<string, string> = {
  doc_agent: 'Claude Opus 4.8',
  code_agent: 'DeepSeek-V4-Pro[1m]',
  test_agent: 'DeepSeek-V4-Flash',
  review_agent: 'GPT-5.4',
};

function getAgentModel(agent: Agent): string {
  return agent.model || AGENT_MODEL_MAP[agent.type] || agent.type;
}

const AGENT_SORT_ORDER: Record<string, number> = {
  DocAgent: 1,
  CodeAgent: 2,
  TestAgent: 3,
  ReviewAgent: 4,
};

function sortAgents(agents: Agent[]): Agent[] {
  return [...agents].sort((a, b) => {
    const orderA = AGENT_SORT_ORDER[a.name?.replace('-01', '')] ?? 99;
    const orderB = AGENT_SORT_ORDER[b.name?.replace('-01', '')] ?? 99;
    return orderA - orderB;
  });
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  return `${(bytes / 1024).toFixed(1)} KB`;
}

export default function Dashboard() {
  const [agents, setAgents] = useState<Agent[]>([]);
  const [intents, setIntents] = useState<Intent[]>([]);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    Promise.all([agentApi.list(), intentApi.list(), taskApi.list(), projectApi.list(1, 200)])
      .then(([a, i, t, p]) => {
        setAgents(sortAgents(a));
        setIntents(i);
        setTasks(t);
        setProjects(p);
      })
      .catch((error: unknown) => console.error(error))
      .finally(() => setLoading(false));
  }, []);

  if (loading) return <Spin size="large" style={{ display: 'block', margin: '100px auto' }} />;

  const onlineAgents = agents.filter((a) => a.status === 'online' || a.status === 'busy').length;
  const parsedIntents = intents.filter((i) => i.status === 'parsed').length;
  const completedTasks = tasks.filter((t) => t.status === 'completed').length;
  const runningTasks = tasks.filter((t) => ['running', 'pending'].includes(t.status)).length;
  const projectCount = projects.length;
  const totalProjectSize = projects.reduce((s, p) => s + (p.total_size || 0), 0);

  const recentIntents = intents.slice(0, 5);
  const recentTasks = tasks.slice(0, 5);
  const recentProjects = projects.slice(0, 5);

  return (
    <div>
      <div className="hero-art">
        <div className="hero-art-content">
          <div className="hero-art-kicker">Intent-driven Agent Collaboration</div>
          <h1 className="hero-art-title">IACP · 智能体协作平台</h1>
          <p className="hero-art-sub">
            以自然语言意图驱动，编排多智能体协作交付软件；由四层知识体系持续沉淀经验—— RAG 找依据 ·
            LLMWiki 整理 · Ontology 对齐业务 · Neo4j 连关系。
          </p>
          <div className="hero-art-chips">
            <span className="hero-art-chip">{onlineAgents} 在线智能体</span>
            <span className="hero-art-chip">{projectCount} 个项目</span>
            <span className="hero-art-chip">{completedTasks} 已完成任务</span>
          </div>
        </div>
      </div>

      <div className="stat-gallery">
        <div className="stat-card">
          <Statistic
            title="在线智能体"
            value={onlineAgents}
            suffix={`/ ${agents.length}`}
            valueStyle={{ color: '#5c6b4a' }}
          />
        </div>
        <div className="stat-card">
          <Statistic
            title="已解析意图"
            value={parsedIntents}
            suffix={`/ ${intents.length}`}
            valueStyle={{ color: '#8a6540' }}
          />
        </div>
        <div className="stat-card">
          <Statistic title="运行中任务" value={runningTasks} valueStyle={{ color: '#86681f' }} />
        </div>
        <div className="stat-card">
          <Statistic title="已完成任务" value={completedTasks} valueStyle={{ color: '#5c6b4a' }} />
        </div>
        <div className="stat-card">
          <Statistic title="项目总数" value={projectCount} valueStyle={{ color: '#6f5f45' }} />
        </div>
        <div className="stat-card">
          <Statistic
            title="项目总大小"
            value={formatSize(totalProjectSize)}
            valueStyle={{ color: '#8c4136', fontSize: totalProjectSize > 999999 ? 20 : 28 }}
          />
        </div>
      </div>

      <Row gutter={[16, 16]}>
        <Col xs={24} lg={8}>
          <Card
            title={
              <div>
                <div className="section-label">Agents</div>
                <div className="section-head-title" style={{ marginTop: 4 }}>
                  智能体概览
                </div>
              </div>
            }
            size="small"
          >
            <List
              data-i18n-ignore
              dataSource={agents}
              renderItem={(a) => (
                <List.Item
                  extra={<Tag color={a.status === 'online' ? 'success' : 'error'}>{a.status}</Tag>}
                >
                  <List.Item.Meta
                    avatar={<span className={`status-dot ${a.status}`} />}
                    title={a.name}
                    description={getAgentModel(a)}
                  />
                </List.Item>
              )}
            />
          </Card>
        </Col>
        <Col xs={24} lg={8}>
          <Card
            title={
              <div>
                <div className="section-label">Intents</div>
                <div className="section-head-title" style={{ marginTop: 4 }}>
                  最近意图
                </div>
              </div>
            }
            size="small"
          >
            <List
              data-i18n-ignore
              dataSource={recentIntents}
              locale={{ emptyText: '暂无意图' }}
              renderItem={(i) => (
                <List.Item>
                  <List.Item.Meta
                    title={
                      <Typography.Text ellipsis style={{ maxWidth: 300 }}>
                        {i.user_input}
                      </Typography.Text>
                    }
                    description={
                      <span>
                        <Tag>{i.status}</Tag>
                        {i.parsed?.intent_type && <Tag color="blue">{i.parsed.intent_type}</Tag>}
                        {i.parsed?.confidence != null && (
                          <span style={{ fontSize: 12, color: '#6b6455' }}>
                            置信度: {(i.parsed.confidence * 100).toFixed(0)}%
                          </span>
                        )}
                      </span>
                    }
                  />
                </List.Item>
              )}
            />
          </Card>
        </Col>
        <Col xs={24} lg={8}>
          <Card
            title={
              <div>
                <div className="section-label">Projects</div>
                <div className="section-head-title" style={{ marginTop: 4 }}>
                  最近项目
                </div>
              </div>
            }
            size="small"
          >
            <List
              data-i18n-ignore
              dataSource={recentProjects}
              locale={{ emptyText: '暂无项目' }}
              renderItem={(p) => (
                <List.Item extra={<Tag color="blue">{p.file_count} 文件</Tag>}>
                  <List.Item.Meta
                    title={
                      <Typography.Text ellipsis style={{ maxWidth: 220 }}>
                        {p.name}
                      </Typography.Text>
                    }
                    description={
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {formatSize(p.total_size)}
                      </Typography.Text>
                    }
                  />
                </List.Item>
              )}
            />
          </Card>
        </Col>
      </Row>

      <Row gutter={[16, 16]} style={{ marginTop: 16 }}>
        <Col span={24}>
          <Card
            title={
              <div>
                <div className="section-label">Tasks</div>
                <div className="section-head-title" style={{ marginTop: 4 }}>
                  最近任务
                </div>
              </div>
            }
            size="small"
          >
            <List
              data-i18n-ignore
              dataSource={recentTasks}
              locale={{ emptyText: '暂无任务' }}
              renderItem={(t) => (
                <List.Item>
                  <List.Item.Meta
                    title={
                      <Typography.Text style={{ fontSize: 13 }}>
                        任务 {t.id.slice(0, 8)}...
                      </Typography.Text>
                    }
                    description={
                      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                        <Tag
                          color={
                            t.status === 'completed'
                              ? 'success'
                              : t.status === 'failed'
                                ? 'error'
                                : 'default'
                          }
                        >
                          {t.status}
                        </Tag>
                        {t.subtasks?.map((st: SubTask) => (
                          <Tag
                            key={st.id}
                            color={
                              st.status === 'completed'
                                ? 'success'
                                : st.status === 'failed'
                                  ? 'error'
                                  : 'default'
                            }
                          >
                            {st.description?.slice(0, 20)}...
                          </Tag>
                        ))}
                      </div>
                    }
                  />
                </List.Item>
              )}
            />
          </Card>
        </Col>
      </Row>
    </div>
  );
}
