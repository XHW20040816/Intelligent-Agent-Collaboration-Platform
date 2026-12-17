import { api } from './client';

/** 用户与角色（管理员为主）。 */

export interface PlatformUser {
  id: string;
  username: string;
  nickname: string;
  email?: string | null;
  role: string;
  /** 所属团队：知识条目 visibility=team 时按此判定可见范围 */
  team_id?: string | null;
  status: string;
  permissions?: string[];
  created_at?: string | null;
  updated_at?: string | null;
}

export interface UserPage {
  items: PlatformUser[];
  total: number;
  page: number;
  page_size: number;
}

export const userApi = {
  me: () => api.get('/users/me').then((r) => r.data as PlatformUser),
  list: (page = 1, pageSize = 20, q = '') =>
    api
      .get('/users', { params: { page, page_size: pageSize, ...(q ? { q } : {}) } })
      .then((r) => r.data as UserPage),
  get: (id: string) => api.get(`/users/${id}`).then((r) => r.data as PlatformUser),
  updateStatus: (id: string, status: 'active' | 'disabled') =>
    api.put(`/users/${id}/status`, { status }).then((r) => r.data),
  updateRole: (id: string, role: string) =>
    api.put(`/users/${id}/role`, { role }).then((r) => r.data),
  // 分配/移出团队（team_id 为 null 表示移出）
  updateTeam: (id: string, teamId: string | null) =>
    api
      .put(`/users/${id}/team`, { team_id: teamId })
      .then((r) => r.data as { id: string; team_id: string | null }),
  resetPassword: (id: string) =>
    api
      .post(`/users/${id}/reset-password`)
      .then((r) => r.data as { temporary_password: string; detail: string }),
  setNotificationEmail: (email: string) =>
    api
      .put('/users/me/notification-email', { email })
      .then((r) => r.data as { id: string; email: string }),
  roles: () =>
    api.get('/roles').then(
      (r) =>
        r.data as {
          items: { name: string; label: string; permissions: string[]; builtin: boolean }[];
          assignable: string[];
        },
    ),
  createRole: (name: string, label: string, permissions: string[]) =>
    api.post('/roles', { name, label, permissions }).then((r) => r.data),
  deleteRole: (name: string) => api.delete(`/roles/${name}`).then((r) => r.data),
  // 编辑自定义角色的显示名与权限点（内置角色后端拒绝）
  updateRoleDef: (name: string, label: string, permissions: string[]) =>
    api.put(`/roles/${name}`, { name, label, permissions }).then((r) => r.data),
};
