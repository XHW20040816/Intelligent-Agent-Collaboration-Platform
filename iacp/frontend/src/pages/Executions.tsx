import { useEffect, useState, useRef, useCallback } from 'react';
import { apiErrorMessage } from '../utils/apiError';
import {
  Card,
  Button,
  Space,
  Typography,
  Tag,
  Progress,
  List,
  App,
  Row,
  Col,
  Alert,
  Popconfirm,
  Switch,
} from 'antd';
import { ReloadOutlined, CaretRightOutlined, StopOutlined } from '@ant-design/icons';
import { taskApi, executionApi, tokenStore, createStatusWebSocket, fetchAllPages } from '../api';
import type { Task, SubTask } from '../types';

const STATUS_COLORS: Record<string, string> = {
  pending: 'default',
  waiting: 'blue',
  running: 'processing',
  verifying: 'purple',
  healing: 'orange',
  completed: 'success',
  failed: 'error',
  cancelled: 'warning',
};

export default function Executions() {
  const [tasks, setTasks] = useState<Task[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedTask, setSelectedTask] = useState<Task | null>(null);
  const [logs, setLogs] = useState<string[]>([]);
  const [useWebSocket, setUseWebSocket] = useState(false);
  const wsRef = useRef<WebSocket | null>(null);
  const pollRef = useRef<ReturnType<typeof setInterval>>();
  const prevStatusRef = useRef<Record<string, string>>({});
  const { message } = App.useApp();

  const fetchTasks = useCallback(() => {
    fetchAllPages<Task>((page, size) => taskApi.list(page, size))
      .then(setTasks)
      .catch((error: unknown) => console.error(error));
  }, []);

  useEffect(() => {
    setLoading(true);
    fetchTasks();
    setLoading(false);
  }, [fetchTasks]);

  const handleStartExecution = async (taskId: string) => {
    try {
      await executionApi.start(taskId);
      message.success('执行已启动');
      addLog('info', `任务 ${taskId.slice(0, 8)}... 开始执行`);
      startPolling(taskId);
      fetchTasks();
    } catch (err) {
      // 并发双击时后端返回 409，把服务端的说明直接展示出来
      // （detail 也可能是 { code, message }，交给统一解读函数）
      message.error(apiErrorMessage(err, undefined, '启动失败'));
    }
  };

  const handleCancelExecution = async (taskId: string) => {
    try {
      await executionApi.cancel(taskId);
      message.success('取消信号已发送');
      addLog('info', `任务 ${taskId.slice(0, 8)}... 发送取消信号`);
      fetchTasks();
      // 如果正在轮询该任务，停止轮询
      if (pollRef.current) {
        clearInterval(pollRef.current);
        pollRef.current = undefined;
      }
      addLog('info', `任务执行结束，最终状态: cancelled`);
    } catch (e) {
      const status = (e as { response?: { status?: number } })?.response?.status;
      message.error(status === 400 ? '当前状态无法取消' : '取消失败');
    }
  };

  const startPolling = (taskId: string) => {
    if (pollRef.current) clearInterval(pollRef.current);
    prevStatusRef.current = {};
    pollRef.current = setInterval(async () => {
      try {
        const t = await taskApi.get(taskId);

        setTasks((prev) => prev.map((p) => (p.id === taskId ? t : p)));
        setSelectedTask((prev) => (prev?.id === taskId ? t : prev));

        // 只记录状态变更，不重复输出相同的日志
        t.subtasks?.forEach((st: SubTask) => {
          const prev = prevStatusRef.current[st.id];
          if (prev === st.status) return; // 状态未变，跳过
          prevStatusRef.current[st.id] = st.status;

          if (st.status === 'waiting') {
            addLog('info', `[${st.description.slice(0, 20)}] 等待依赖就绪...`);
          } else if (st.status === 'running') {
            addLog('info', `[${st.description.slice(0, 20)}] 运行中...`);
          } else if (st.status === 'healing') {
            addLog('warning', `[${st.description.slice(0, 20)}] 自愈重试中...`);
          } else if (st.status === 'verifying') {
            addLog('info', `[${st.description.slice(0, 20)}] 校验输出...`);
          } else if (st.status === 'completed') {
            addLog('success', `[${st.description.slice(0, 20)}] 完成`);
          } else if (st.status === 'failed') {
            addLog('error', `[${st.description.slice(0, 20)}] 失败: ${st.error_message || ''}`);
          } else if (st.status === 'cancelled') {
            addLog('info', `[${st.description.slice(0, 20)}] 已取消`);
          }
        });

        // 所有子任务已终止 → 停止轮询
        const allTerminal = (t.subtasks || []).every((st: SubTask) =>
          ['completed', 'failed', 'cancelled'].includes(st.status),
        );
        const hasCancelled = (t.subtasks || []).some((st: SubTask) => st.status === 'cancelled');
        const isDone =
          t.status === 'completed' || t.status === 'failed' || t.status === 'cancelled';

        if (allTerminal || isDone) {
          const finalStatus = isDone ? t.status : hasCancelled ? 'cancelled' : 'completed';
          addLog('info', `任务执行结束，最终状态: ${finalStatus}`);
          clearInterval(pollRef.current!);
          pollRef.current = undefined;
          fetchTasks();
        }
      } catch {
        clearInterval(pollRef.current!);
        pollRef.current = undefined;
      }
    }, 2000);
  };

  const addLog = (level: string, text: string) => {
    setLogs((prev) => [
      ...prev.slice(-200),
      `[${new Date().toLocaleTimeString()}] [${level.toUpperCase()}] ${text}`,
    ]);
  };

  useEffect(() => {
    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
      if (wsRef.current) wsRef.current.close();
    };
  }, []);

  // WebSocket 控制（断线后指数退避重连）
  useEffect(() => {
    if (!useWebSocket) return;

    let closed = false;
    let retry = 0;
    let timer: number | undefined;
    let ws: WebSocket | null = null;

    const connect = async () => {
      if (closed) return;
      const sessionOk = await tokenStore.ensureFreshAccessToken();
      if (closed) return;
      if (!sessionOk) {
        message.error('登录状态已失效，无法建立实时连接');
        setUseWebSocket(false);
        return;
      }
      ws = createStatusWebSocket();
      wsRef.current = ws;

      ws.onopen = () => {
        retry = 0;
        addLog('info', 'WebSocket 实时连接已建立');
      };
      ws.onmessage = (e) => {
        try {
          const event = JSON.parse(e.data);
          // 服务端应用层保活 ping：必须回 pong，否则 90s 空闲会被服务端回收
          if (event.type === 'ping') {
            try {
              ws?.send('pong');
            } catch {}
            return;
          }
          if (event.type === 'snapshot') {
            // 重连后的对齐点：拉一次最新任务列表，避免只靠后续增量事件更新
            fetchTasks();
            return;
          }
          const channel = String(event._channel || '');
          // 后端频道名是 iacp:task:status / iacp:subtask:status（冒号分隔），
          // 同时兼容旧的 task_status 命名，避免推送被静默丢弃。
          const isTask = channel.includes('task:status') || channel.includes('task_status');
          const isSubtask =
            channel.includes('subtask:status') || channel.includes('subtask_status');
          if (isSubtask && event.subtask_id) {
            addLog('info', `[WS] 子任务状态: ${event.status}`);
            fetchTasks();
          } else if (isTask && event.task_id) {
            addLog('info', `[WS] 任务状态: ${event.status}`);
            fetchTasks();
          }
        } catch {}
      };
      ws.onclose = () => {
        if (closed) return;
        const delay = Math.min(30000, 1000 * 2 ** retry);
        retry += 1;
        addLog('info', `WebSocket 已断开，${Math.round(delay / 1000)}s 后重连`);
        timer = window.setTimeout(connect, delay);
      };
      ws.onerror = () => addLog('info', 'WebSocket 连接错误');
    };

    connect();

    return () => {
      closed = true;
      if (timer) window.clearTimeout(timer);
      ws?.close();
    };
    // 依赖中排除 fetchTasks：其只读取最新任务列表，不参与 WS 生命周期
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [useWebSocket, message]);

  return (
    <div>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/executions.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Execution Monitor · 实时执行</div>
          <h2 className="page-art-title">执行监控</h2>
          <p className="page-art-sub">分层推进、实时日志与自愈重试，进程尽在掌握。</p>
        </div>
      </div>

      <Space style={{ marginBottom: 16 }}>
        <Button icon={<ReloadOutlined />} onClick={fetchTasks} loading={loading}>
          刷新
        </Button>
        <Space>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            实时推送
          </Typography.Text>
          <Switch
            aria-label="实时推送"
            checked={useWebSocket}
            onChange={(v) => setUseWebSocket(v)}
            size="small"
          />
        </Space>
      </Space>

      {tasks.length === 0 && (
        <Alert message="暂无任务，请先在意图页面提交意图并创建任务" type="info" showIcon />
      )}

      <Row gutter={[16, 16]}>
        <Col xs={24} lg={14}>
          <Card title="任务列表" size="small">
            <List
              dataSource={tasks}
              renderItem={(t) => (
                <List.Item
                  style={{
                    cursor: 'pointer',
                    background: selectedTask?.id === t.id ? '#efe7d6' : undefined,
                  }}
                  onClick={() => setSelectedTask(t)}
                  extra={
                    <Space>
                      {['pending'].includes(t.status) && (
                        <Button
                          size="small"
                          type="primary"
                          icon={<CaretRightOutlined />}
                          onClick={(e) => {
                            e.stopPropagation();
                            handleStartExecution(t.id);
                          }}
                        >
                          执行
                        </Button>
                      )}
                      {['running'].includes(t.status) && (
                        <Popconfirm
                          title="确定要取消执行吗？"
                          description="正在运行的子任务将继续完成，尚未开始的将被跳过。"
                          onConfirm={(e) => {
                            e?.stopPropagation();
                            handleCancelExecution(t.id);
                          }}
                          onCancel={(e) => {
                            e?.stopPropagation();
                          }}
                          okText="确认取消"
                          cancelText="返回"
                        >
                          <Button
                            size="small"
                            danger
                            icon={<StopOutlined />}
                            onClick={(e) => {
                              e.stopPropagation();
                            }}
                          >
                            取消
                          </Button>
                        </Popconfirm>
                      )}
                    </Space>
                  }
                >
                  <List.Item.Meta
                    avatar={
                      <span
                        className={`status-dot ${t.status === 'running' ? 'running' : t.status}`}
                      />
                    }
                    title={
                      <Space>
                        <Typography.Text code style={{ fontSize: 12 }}>
                          {t.id.slice(0, 10)}...
                        </Typography.Text>
                        <Tag color={STATUS_COLORS[t.status]}>{t.status}</Tag>
                      </Space>
                    }
                    description={
                      <div>
                        {t.subtasks?.map((st, i) => (
                          // 子任务描述是业务数据（用户需求文本），不参与界面翻译
                          <Tag
                            key={i}
                            color={STATUS_COLORS[st.status]}
                            style={{ fontSize: 11 }}
                            data-i18n-ignore
                          >
                            {st.description.slice(0, 16)}...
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

        <Col xs={24} lg={10}>
          <Card title="执行日志" size="small">
            <div className="execution-log">
              {logs.length === 0 ? (
                <Typography.Text style={{ color: '#e6e0d3' }}>等待任务执行...</Typography.Text>
              ) : (
                logs.map((l, i) => {
                  let cls = '';
                  if (l.includes('[INFO]')) cls = 'log-info';
                  else if (l.includes('[SUCCESS]')) cls = 'log-success';
                  else if (l.includes('[ERROR]')) cls = 'log-error';
                  return (
                    <div key={i} className={cls}>
                      {l}
                    </div>
                  );
                })
              )}
            </div>
          </Card>

          {selectedTask && (
            <Card title="详情" size="small" style={{ marginTop: 16 }}>
              {selectedTask.subtasks?.map((st) => (
                <div key={st.id} style={{ marginBottom: 12 }}>
                  <div
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                    }}
                  >
                    <Typography.Text strong style={{ fontSize: 13 }}>
                      {st.description}
                    </Typography.Text>
                    <Tag color={STATUS_COLORS[st.status]}>{st.status}</Tag>
                  </div>
                  {[
                    'waiting',
                    'running',
                    'healing',
                    'verifying',
                    'completed',
                    'failed',
                    'cancelled',
                  ].includes(st.status) && (
                    <Progress
                      percent={
                        st.status === 'waiting'
                          ? 10
                          : st.status === 'running'
                            ? 40
                            : st.status === 'healing'
                              ? 50
                              : st.status === 'verifying'
                                ? 80
                                : st.status === 'completed' || st.status === 'cancelled'
                                  ? 100
                                  : 0
                      }
                      status={
                        st.status === 'failed'
                          ? 'exception'
                          : st.status === 'healing'
                            ? 'active'
                            : st.status === 'waiting' || st.status === 'verifying'
                              ? 'active'
                              : st.status === 'cancelled'
                                ? 'normal'
                                : st.status === 'completed'
                                  ? 'success'
                                  : 'active'
                      }
                      strokeColor={
                        st.status === 'healing'
                          ? '#b07a4f'
                          : st.status === 'cancelled'
                            ? '#86681f'
                            : st.status === 'waiting'
                              ? '#8a6540'
                              : st.status === 'verifying'
                                ? '#6f5f45'
                                : undefined
                      }
                      size="small"
                    />
                  )}
                  {st.error_message && (
                    <Typography.Text type="danger" style={{ fontSize: 12 }}>
                      {st.error_message.slice(0, 200)}
                    </Typography.Text>
                  )}
                </div>
              ))}
            </Card>
          )}
        </Col>
      </Row>
    </div>
  );
}
