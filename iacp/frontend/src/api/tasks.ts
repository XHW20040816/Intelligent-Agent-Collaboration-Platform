import { api } from './client';

/** 任务、执行与批量激活。 */

export const taskApi = {
  create: (intentId: string, runtimeProfile: 'flash' | 'pro' = 'flash') =>
    api
      .post('/tasks', { intent_id: intentId, runtime_profile: runtimeProfile })
      .then((r) => r.data),
  start: (id: string) => api.post(`/executions/${id}/start`).then((r) => r.data),
  list: (page = 1, pageSize = 50) =>
    api.get('/tasks', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/tasks/${id}`).then((r) => r.data),
};

export const executionApi = {
  start: (taskId: string) => api.post(`/executions/${taskId}/start`).then((r) => r.data),
  cancel: (taskId: string) => api.post(`/executions/${taskId}/cancel`).then((r) => r.data),
  // 从失败节点续跑：已完成的节点不重跑，只补没跑完的
  resume: (taskId: string) => api.post(`/executions/${taskId}/resume`).then((r) => r.data),
};

/** Agent 批量审批（管理员一键把 pending 全部激活）。 */
export const configApi = {
  activateAll: () => api.post('/config/activate-all').then((r) => r.data),
};
