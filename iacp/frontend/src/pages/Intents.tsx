import { useState, useEffect } from 'react';
import {
  Card,
  Input,
  Button,
  Space,
  Typography,
  Tag,
  List,
  Spin,
  Divider,
  Alert,
  Steps,
  Select,
  Segmented,
  Checkbox,
  App,
  Tooltip,
} from 'antd';
import { SendOutlined, HistoryOutlined, FolderOutlined, PlusOutlined } from '@ant-design/icons';
import { intentApi, taskApi, projectApi, skillApi } from '../api';
import { useDraft } from '../hooks/useDraft';
import type { Intent, SemanticContext, Project } from '../types';

/** 可用技能的触发词（后端 /skills/triggers，只有名字+简介，不含正文） */
interface SkillTriggerOption {
  name: string;
  trigger: string;
  display_name?: string;
  description?: string;
}

/** 执行面选择：跟随用户上次选择，刷新后保持，不强制回落到 Flash。 */
const RUNTIME_PROFILE_KEY = 'iacp-runtime-profile';

function readStoredProfile(): 'flash' | 'pro' {
  try {
    return localStorage.getItem(RUNTIME_PROFILE_KEY) === 'pro' ? 'pro' : 'flash';
  } catch {
    return 'flash';
  }
}

function renderSemanticContext(ctx: SemanticContext | undefined | null) {
  if (!ctx) return null;

  return (
    <>
      <Divider orientation="left">语义上下文</Divider>
      <div
        style={{
          background: '#f3eee2',
          borderRadius: 8,
          padding: 12,
          marginBottom: 12,
          border: '1px solid #e0d8c5',
        }}
      >
        <Space direction="vertical" size="small" style={{ width: '100%' }}>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
            <Typography.Text strong style={{ fontSize: 13 }}>
              领域：
            </Typography.Text>
            <Tag color="geekblue">{ctx.domain}</Tag>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              (置信度 {ctx.confidence != null ? `${(ctx.confidence * 100).toFixed(0)}%` : '-'})
            </Typography.Text>
          </div>

          {Object.keys(ctx.terms || {}).length > 0 && (
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'flex-start' }}>
              <Typography.Text strong style={{ marginTop: 4, fontSize: 13 }}>
                术语解释：
              </Typography.Text>
              <Space size={[4, 4]} wrap>
                {Object.entries(ctx.terms).map(([term, def]) => (
                  <Tag key={term} color="purple" style={{ maxWidth: 400 }} title={def}>
                    {term}: {def.length > 40 ? def.slice(0, 40) + '...' : def}
                  </Tag>
                ))}
              </Space>
            </div>
          )}

          {(ctx.constraints || []).length > 0 && (
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'flex-start' }}>
              <Typography.Text strong style={{ marginTop: 4, fontSize: 13 }}>
                非功能约束：
              </Typography.Text>
              <Space size={[4, 4]} wrap>
                {ctx.constraints.map((c, i) => (
                  <Tag key={i} color="cyan">
                    {c}
                  </Tag>
                ))}
              </Space>
            </div>
          )}
        </Space>
      </div>
    </>
  );
}

function errorMessage(error: unknown, fallback: string): string {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

export default function Intents() {
  const { message } = App.useApp();
  const [submitting, setSubmitting] = useState(false);
  // 离线草稿：输入 500ms 后落 localStorage，刷新/断网回来可一键恢复
  const draft = useDraft<string>('intent-input', '');
  const userInput = draft.value;
  const setUserInput = draft.setValue;
  const [currentIntent, setCurrentIntent] = useState<Intent | null>(null);
  const [history, setHistory] = useState<Intent[]>([]);
  const [creatingTask, setCreatingTask] = useState(false);
  const [taskId, setTaskId] = useState<string | null>(null);
  // 档位在创建任务时固定：Flash=低延迟轻量，Pro=LangGraph 持久化编排
  const [runtimeProfile, setRuntimeProfile] = useState<'flash' | 'pro'>(readStoredProfile);
  const [executionResult, setExecutionResult] = useState<{
    type: 'success' | 'error';
    text: string;
  } | null>(null);
  const [projects, setProjects] = useState<Project[]>([]);
  const [selectedProjectId, setSelectedProjectId] = useState<string | undefined>(undefined);
  const [createNew, setCreateNew] = useState(false);
  const [newProjectName, setNewProjectName] = useState('');
  const [skillTriggers, setSkillTriggers] = useState<SkillTriggerOption[]>([]);

  useEffect(() => {
    try {
      localStorage.setItem(RUNTIME_PROFILE_KEY, runtimeProfile);
    } catch {
      // 隐私模式下 localStorage 不可用时仅影响"记住选择"，不影响建任务
    }
  }, [runtimeProfile]);

  const handleRuntimeProfileChange = (value: 'flash' | 'pro') => {
    setRuntimeProfile(value);
    // 已为当前意图建过任务时，切档表示"用新档位再建一个任务"：
    // 旧任务保留在任务列表，这里只清空本地 taskId，让主按钮重新创建。
    if (taskId) {
      setTaskId(null);
      setExecutionResult(null);
    }
  };

  useEffect(() => {
    projectApi
      .list(1, 200)
      .then(setProjects)
      .catch(() => {});
    // 技能改为显式调用：把可用技能列出来，点击即写入需求文本
    skillApi
      .triggers()
      .then(setSkillTriggers)
      .catch(() => {});
  }, []);

  const insertTrigger = (trigger: string) => {
    setUserInput((prev) => {
      const trimmed = prev.replace(/\s+$/, '');
      // 同一技能不重复插入
      if (trimmed.includes(trigger)) return trimmed;
      return trimmed ? `${trimmed} ${trigger}` : trigger;
    });
  };

  const handleSubmit = async () => {
    if (!userInput.trim()) {
      message.error('请输入开发意图');
      return;
    }
    if (createNew && !newProjectName.trim()) {
      message.error('请输入新项目名称');
      return;
    }
    setSubmitting(true);
    setCurrentIntent(null);
    setTaskId(null);
    setExecutionResult(null);
    try {
      const projectId = createNew ? undefined : selectedProjectId;
      const name = createNew ? newProjectName.trim() : undefined;
      const result = await intentApi.submit(userInput.trim(), projectId, name);
      if (result.status === 'failed' || !result.parsed) {
        // 后端已把真实失败原因写进 parsed.error（如"5 个模型全部调用失败 →
        // Deepseek-Flash: 400 不支持的模型名"）。直接展示，省得用户只能看到
        // 笼统的"请修改描述后重试"，误以为是自己描述的问题。
        const detail = (result.parsed as { error?: string } | undefined)?.error;
        const text = detail
          ? `意图解析失败：${detail.length > 300 ? `${detail.slice(0, 300)}…` : detail}`
          : '意图解析失败，请修改描述后重试';
        setExecutionResult({ type: 'error', text });
        message.error(text);
        return;
      }
      setCurrentIntent(result);
      setHistory((prev) => [result, ...prev]);
      // 意图已成功落库，草稿不再需要（输入框文字保留，方便继续追加）
      draft.clear();
      if (createNew) {
        projectApi
          .list(1, 200)
          .then(setProjects)
          .catch(() => {});
        setCreateNew(false);
        setNewProjectName('');
      }
    } catch (error) {
      const text = `提交意图失败：${errorMessage(error, '请检查后端服务')}`;
      setExecutionResult({ type: 'error', text });
      message.error(text);
    } finally {
      setSubmitting(false);
    }
  };

  const handleSelectHistory = (intent: Intent) => {
    setCurrentIntent(intent);
    setTaskId(null);
    setExecutionResult(null);
  };

  const handleCreateTask = async () => {
    // 按钮仅在存在解析结果时渲染，且创建过程中会被禁用；此防御分支在界面交互下不可达
    /* v8 ignore next */
    if (!currentIntent || creatingTask) return;
    setCreatingTask(true);
    setExecutionResult(null);
    let stage = '创建任务';
    try {
      let createdTaskId = taskId;
      if (!createdTaskId) {
        const task = await taskApi.create(currentIntent.id, runtimeProfile);
        createdTaskId = task.id;
        if (!createdTaskId) throw new Error('后端未返回任务 ID');
        setTaskId(createdTaskId);
      }
      stage = '启动执行';
      const execution = await taskApi.start(createdTaskId);
      const text = `任务已创建并启动执行：${execution.status || 'started'}`;
      setExecutionResult({ type: 'success', text });
      message.success('任务创建成功，执行已启动');
    } catch (error) {
      const text = `${stage}失败：${errorMessage(error, '请检查后端服务')}`;
      setExecutionResult({ type: 'error', text });
      message.error(text);
    } finally {
      setCreatingTask(false);
    }
  };

  return (
    <div style={{ maxWidth: 900 }}>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/intents.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Intent Submission · 自然语言驱动</div>
          <h2 className="page-art-title">意图提交</h2>
          <p className="page-art-sub">如向神谕陈情：一句话描述所求，系统解析为结构化五元组。</p>
        </div>
      </div>

      <Card title="提交开发意图" style={{ marginBottom: 16 }}>
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 12,
            flexWrap: 'wrap',
            marginBottom: 12,
          }}
        >
          <Typography.Text strong>档位</Typography.Text>
          <Segmented
            value={runtimeProfile}
            onChange={(value) => handleRuntimeProfileChange(value as 'flash' | 'pro')}
            disabled={submitting || creatingTask}
            options={[
              { value: 'flash', label: 'Flash · 低延迟' },
              { value: 'pro', label: 'Pro · 持久化编排' },
            ]}
          />
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {runtimeProfile === 'pro'
              ? 'Pro：LangGraph 持久化编排、可恢复'
              : 'Flash：原版 DAG，低延迟轻量'}
          </Typography.Text>
        </div>
        <Space.Compact style={{ width: '100%' }}>
          <Input.TextArea
            value={userInput}
            onChange={(e) => setUserInput(e.target.value)}
            placeholder='用自然语言描述开发任务，例如："@ui-ux-pro-max 帮我用 Python FastAPI 写一个用户登录接口，包含 JWT 认证"（@技能名 可显式调用技能）'
            autoSize={{ minRows: 3, maxRows: 6 }}
            disabled={submitting}
            onPressEnter={(e) => {
              if (e.ctrlKey || e.metaKey) {
                e.preventDefault();
                handleSubmit();
              }
            }}
          />
        </Space.Compact>

        {draft.existing && (
          <Alert
            style={{ marginTop: 10 }}
            type="info"
            showIcon
            message="检测到未提交的草稿"
            description={`保存于 ${new Date(draft.existing.savedAt).toLocaleString()}，可恢复上次输入的内容。`}
            action={
              <Space direction="vertical" size={4}>
                <Button size="small" type="primary" onClick={draft.restore}>
                  恢复
                </Button>
                <Button size="small" onClick={draft.discard}>
                  丢弃
                </Button>
              </Space>
            }
          />
        )}

        {skillTriggers.length > 0 && (
          <div style={{ marginTop: 10 }}>
            <Space size={[6, 6]} wrap>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                技能调用：
              </Typography.Text>
              {skillTriggers.map((s) => {
                const active = userInput.includes(s.trigger);
                return (
                  <Tooltip
                    key={s.name}
                    title={
                      s.description
                        ? `${s.display_name || s.name}｜${s.description}`
                        : s.display_name || s.name
                    }
                  >
                    <Tag
                      color={active ? 'purple' : undefined}
                      style={{ cursor: 'pointer', fontSize: 12 }}
                      onClick={() => insertTrigger(s.trigger)}
                    >
                      {s.trigger}
                    </Tag>
                  </Tooltip>
                );
              })}
            </Space>
            <div style={{ marginTop: 4 }}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                点击标签即写入需求（紫色为已选中）；不写触发词时只注入该角色的核心技能。
              </Typography.Text>
            </div>
          </div>
        )}
        <div
          style={{
            marginTop: 12,
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            flexWrap: 'wrap',
            gap: 8,
          }}
        >
          {createNew ? (
            <Input
              placeholder="输入新项目名称"
              value={newProjectName}
              onChange={(e) => setNewProjectName(e.target.value)}
              style={{ width: 240 }}
              prefix={<PlusOutlined />}
            />
          ) : (
            <Select
              aria-label="关联项目"
              allowClear
              placeholder="选择关联项目（可选）"
              style={{ width: 260 }}
              value={selectedProjectId}
              onChange={setSelectedProjectId}
              options={projects.map((p) => ({ label: p.name, value: p.id }))}
              notFoundContent="暂无项目"
              prefix={<FolderOutlined />}
            />
          )}
          <Checkbox checked={createNew} onChange={(e) => setCreateNew(e.target.checked)}>
            创建新项目
          </Checkbox>
          {!createNew && !selectedProjectId && (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              不选项目也可以提交：执行完成后会自动建一个项目存放生成的文件
            </Typography.Text>
          )}
          <div style={{ display: 'flex', alignItems: 'center', gap: 16 }}>
            <Typography.Text type="secondary">Ctrl + Enter 提交</Typography.Text>
            <Button
              type="primary"
              icon={<SendOutlined />}
              onClick={handleSubmit}
              loading={submitting}
              disabled={!userInput.trim()}
            >
              {submitting ? '解析中...' : '提交意图'}
            </Button>
          </div>
        </div>
      </Card>

      {submitting && (
        <Spin tip="LLM 意图解析中..." style={{ display: 'block', margin: '40px auto' }} />
      )}

      {executionResult && !currentIntent && !submitting && (
        <Alert
          type={executionResult.type}
          message={executionResult.text}
          showIcon
          style={{ marginBottom: 16 }}
        />
      )}

      {currentIntent && !submitting && (
        <Card title="意图解析结果" style={{ marginBottom: 16 }}>
          <Descriptions column={2}>
            <Descriptions.Item label="意图类型">
              <Tag color="blue">{currentIntent.parsed?.intent_type}</Tag>
            </Descriptions.Item>
            <Descriptions.Item label="置信度">
              {currentIntent.parsed?.confidence != null
                ? `${(currentIntent.parsed.confidence * 100).toFixed(0)}%`
                : '-'}
            </Descriptions.Item>
            <Descriptions.Item label="目标" span={2}>
              {currentIntent.parsed?.target_description}
            </Descriptions.Item>
            <Descriptions.Item label="调用技能" span={2}>
              {(currentIntent.skill_triggers || []).length > 0 ? (
                <Space size={[4, 4]} wrap>
                  {currentIntent.skill_triggers!.map((t) => (
                    <Tag key={t} color="purple">
                      {t}
                    </Tag>
                  ))}
                </Space>
              ) : (
                <Typography.Text type="secondary">未显式指定（仅注入角色核心技能）</Typography.Text>
              )}
            </Descriptions.Item>
            {currentIntent.parsed?.constraints && (
              <Descriptions.Item label="技术栈" span={2}>
                <Space>
                  {currentIntent.parsed.constraints.language && (
                    <Tag>{currentIntent.parsed.constraints.language}</Tag>
                  )}
                  {currentIntent.parsed.constraints.framework && (
                    <Tag color="blue">{currentIntent.parsed.constraints.framework}</Tag>
                  )}
                </Space>
              </Descriptions.Item>
            )}
          </Descriptions>

          {renderSemanticContext(
            currentIntent.semantic_context || currentIntent.parsed?.semantic_context,
          )}

          <Divider orientation="left">子任务拆分</Divider>
          <Steps
            direction="vertical"
            size="small"
            current={-1}
            items={currentIntent.parsed?.subtasks?.map((st) => ({
              title: <Typography.Text strong>{st.description}</Typography.Text>,
              description: (
                <Space size={4}>
                  <Tag color="purple">{st.agent_type}</Tag>
                  <span style={{ fontSize: 12, color: '#6b6455' }}>node_id: {st.node_id}</span>
                  {st.dependencies?.length > 0 && (
                    <Tag color="orange">依赖: {st.dependencies.join(', ')}</Tag>
                  )}
                </Space>
              ),
            }))}
          />

          {currentIntent.parsed?.requirements && (
            <>
              <Divider orientation="left">需求列表</Divider>
              <ul style={{ paddingLeft: 20 }}>
                {currentIntent.parsed.requirements.map((r, i) => (
                  <li key={i}>{r}</li>
                ))}
              </ul>
            </>
          )}

          <Divider />
          <Space>
            <Button
              type="primary"
              onClick={handleCreateTask}
              loading={creatingTask}
              disabled={creatingTask}
            >
              {taskId ? '重新启动执行' : '创建任务并执行'}
            </Button>
            {taskId && (
              <Alert type="info" message={`任务已创建: ${taskId.slice(0, 12)}...`} showIcon />
            )}
            {executionResult && (
              <Alert type={executionResult.type} message={executionResult.text} showIcon />
            )}
          </Space>
        </Card>
      )}

      {history.length > 0 && (
        <Card
          title={
            <>
              <HistoryOutlined /> 历史意图
            </>
          }
          size="small"
        >
          <List
            dataSource={history.slice(0, 10)}
            renderItem={(item) => (
              <List.Item onClick={() => handleSelectHistory(item)} style={{ cursor: 'pointer' }}>
                <List.Item.Meta
                  title={
                    <Typography.Text ellipsis style={{ maxWidth: 600 }}>
                      {item.user_input}
                    </Typography.Text>
                  }
                  description={
                    <Space size={4}>
                      <Tag>{item.status}</Tag>
                      {item.parsed?.intent_type && (
                        <Tag color="blue">{item.parsed.intent_type}</Tag>
                      )}
                    </Space>
                  }
                />
              </List.Item>
            )}
          />
        </Card>
      )}
    </div>
  );
}

function Descriptions({ column, children }: { column: number; children: React.ReactNode }) {
  return (
    <div
      style={{
        display: 'grid',
        gridTemplateColumns: `repeat(${column}, 1fr)`,
        gap: 0,
        border: '1px solid #e4dcc9',
        borderRadius: 8,
        overflow: 'hidden',
      }}
    >
      {children}
    </div>
  );
}

Descriptions.Item = function ({
  label,
  children,
  span,
}: {
  label: string;
  children: React.ReactNode;
  span?: number;
}) {
  return (
    <div
      style={{
        padding: '8px 12px',
        borderBottom: '1px solid #e4dcc9',
        gridColumn: span ? `span ${span}` : undefined,
        display: 'flex',
        gap: 8,
      }}
    >
      <span style={{ color: '#6b6455', fontSize: 13, minWidth: 70 }}>{label}</span>
      <span style={{ fontSize: 13 }}>{children}</span>
    </div>
  );
};
