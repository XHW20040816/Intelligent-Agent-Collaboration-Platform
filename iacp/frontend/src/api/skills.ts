import { api } from './client';

/** 技能（Skill）管理：CRUD、启停与上传。 */

export const skillApi = {
  list: () => api.get('/skills').then((r) => r.data),
  // 可用技能的触发词清单（只有名字+简介，不含正文），用于需求输入框快捷插入 @技能名
  triggers: () => api.get('/skills/triggers').then((r) => r.data),
  get: (id: string) => api.get(`/skills/${id}`).then((r) => r.data),
  create: (data: {
    name: string;
    display_name: string;
    description?: string;
    enabled?: boolean;
    content?: string;
    config?: Record<string, unknown>;
  }) => api.post('/skills', data).then((r) => r.data),
  update: (
    id: string,
    data: {
      display_name?: string;
      description?: string;
      enabled?: boolean;
      content?: string;
      config?: Record<string, unknown>;
    },
  ) => api.put(`/skills/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/skills/${id}`).then((r) => r.data),
  toggle: (id: string) => api.post(`/skills/${id}/toggle`).then((r) => r.data),
  upload: (file: File) => {
    const formData = new FormData();
    formData.append('file', file);
    return api
      .post('/skills/upload', formData, {
        headers: { 'Content-Type': 'multipart/form-data' },
      })
      .then((r) => r.data);
  },
};
