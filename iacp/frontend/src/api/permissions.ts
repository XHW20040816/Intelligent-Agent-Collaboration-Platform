import { api } from './client';

/** 权限点与路径规则（管理员）。 */

export interface PermissionPoint {
  key: string;
  label: string;
  resource: string;
}

export interface PathRuleItem {
  id: string;
  prefix: string;
  method_scope: 'GET' | 'WRITE' | 'ALL';
  permission: string;
  enabled: boolean;
}

export const permissionAdminApi = {
  listPoints: () =>
    api.get('/admin/permissions').then((r) => r.data as { items: PermissionPoint[] }),
  upsertPoint: (key: string, label: string, resource = '') =>
    api.post('/admin/permissions', { key, label, resource }).then((r) => r.data as PermissionPoint),
  deletePoint: (key: string) => api.delete(`/admin/permissions/${key}`).then((r) => r.data),
  listPathRules: () =>
    api.get('/admin/path-rules').then((r) => r.data as { items: PathRuleItem[] }),
  upsertPathRule: (data: Partial<PathRuleItem>) =>
    api.post('/admin/path-rules', data).then((r) => r.data as PathRuleItem),
  deletePathRule: (id: string) => api.delete(`/admin/path-rules/${id}`).then((r) => r.data),
};
