import { api, LONG_RUNNING_TIMEOUT } from './client';

import type { AgentRuntimeInfo } from '../types';

/** 智能体注册、审批与托管进程。 */

export const agentApi = {
  list: (page = 1, pageSize = 50) =>
    api.get('/agents', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/agents/${id}`).then((r) => r.data),
  create: (data: {
    name: string;
    type: string;
    model: string;
    api_format: string;
    base_url?: string;
    api_key: string;
    description?: string;
    capabilities?: unknown[];
    endpoint?: string;
  }) => api.post('/agents/mine', data).then((r) => r.data),
  // 管理员注册全局智能体（POST /agents）：非管理员走 /agents/mine
  createGlobal: (data: {
    name: string;
    type: string;
    model: string;
    api_format: string;
    base_url?: string;
    api_key: string;
    description?: string;
    capabilities?: unknown[];
    endpoint?: string;
  }) => api.post('/agents', data).then((r) => r.data),
  // 管理员单条审批自注册 Agent（pending → online）
  approve: (id: string) => api.post(`/agents/${id}/approve`).then((r) => r.data),
  update: (
    id: string,
    data: {
      name?: string;
      type?: string;
      model?: string;
      api_format?: string;
      base_url?: string;
      api_key?: string;
      description?: string;
      capabilities?: unknown[];
      endpoint?: string;
    },
  ) => api.put(`/agents/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/agents/${id}`).then((r) => r.data),
  // 托管进程三件套：启动/停止是同步等子进程自检的请求，给足超时
  runtime: (id: string) => api.get(`/agents/${id}/runtime`).then((r) => r.data as AgentRuntimeInfo),
  startRuntime: (id: string) =>
    api
      .post(`/agents/${id}/runtime/start`, null, { timeout: LONG_RUNNING_TIMEOUT })
      .then((r) => r.data as { managed: boolean; runtime: AgentRuntimeInfo }),
  stopRuntime: (id: string) =>
    api.post(`/agents/${id}/runtime/stop`).then((r) => r.data as { stopped: boolean }),
};
