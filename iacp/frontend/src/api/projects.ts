import { api } from './client';

import type { ProjectAclItem } from '../types';

/** 项目空间：上传、文件读写、验证、ACL 与所有权转交。 */

/** 保留路径分隔符，逐个编码片段，兼容 #、?、%、空格等字符。 */
export function encodeFilePath(filePath: string): string {
  return filePath.split('/').map(encodeURIComponent).join('/');
}

export const projectApi = {
  upload: (fileOrFiles: File | File[], name?: string, description?: string) => {
    const relativePath = (file: File) =>
      (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
    const formData = new FormData();
    if (Array.isArray(fileOrFiles)) {
      fileOrFiles.forEach((f) => {
        formData.append('files', f, relativePath(f));
      });
    } else {
      formData.append('file', fileOrFiles, relativePath(fileOrFiles));
    }
    if (name) formData.append('name', name);
    if (description) formData.append('description', description);
    return api.post('/projects/upload', formData).then((r) => r.data);
  },
  list: (page = 1, pageSize = 50) =>
    api.get('/projects', { params: { page, page_size: pageSize } }).then((r) => r.data),
  get: (id: string) => api.get(`/projects/${id}`).then((r) => r.data),
  rename: (id: string, name: string) =>
    api.put(`/projects/${id}/name`, { name }).then((r) => r.data),
  tree: (id: string) => api.get(`/projects/${id}/tree`).then((r) => r.data),
  readFile: (projectId: string, filePath: string) =>
    api.get(`/projects/${projectId}/files/${encodeFilePath(filePath)}`).then((r) => r.data),
  downloadFile: (projectId: string, filePath: string) =>
    api
      .get(`/projects/${projectId}/download/${encodeFilePath(filePath)}`, { responseType: 'blob' })
      .then((r) => r.data as Blob),
  writeFile: (projectId: string, filePath: string, content: string) =>
    api
      .put(`/projects/${projectId}/files/${encodeFilePath(filePath)}`, { content })
      .then((r) => r.data),
  // 手动重新验证：改完文件后刷新编译结论，不必重跑整个任务
  verify: (id: string) => api.post(`/projects/${id}/verify`).then((r) => r.data),
  delete: (id: string) => api.delete(`/projects/${id}`).then((r) => r.data),
  // 资源级 ACL：owner/管理员/被授予 manage 的成员可查看（其他人 403）
  acl: (id: string) =>
    api.get(`/projects/${id}/acl`).then((r) => r.data as { items: ProjectAclItem[] }),
  // 授权写入：仅 owner/管理员，grantee 会做存在性校验，perm 为 read/write/manage
  // actions 非空时收窄到具体操作（如 file:write），not_before 用于延迟生效
  grantAcl: (
    id: string,
    data: {
      grantee_type: 'user' | 'role';
      grantee_id: string;
      perm: string;
      not_before?: string | null;
      expires_at?: string | null;
      actions?: string[] | null;
    },
  ) => api.post(`/projects/${id}/acl`, data).then((r) => r.data as ProjectAclItem),
  revokeAcl: (id: string, aclId: string) =>
    api.delete(`/projects/${id}/acl/${aclId}`).then((r) => r.data as { deleted: string }),
  // 转交所有权：有在途任务时后端返回 409，需先完成或取消
  transfer: (id: string, newOwnerId: string) =>
    api
      .post(`/projects/${id}/transfer`, { new_owner_id: newOwnerId })
      .then((r) => r.data as { project_id: string; owner_id: string }),
};
