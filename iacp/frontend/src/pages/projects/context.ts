import { createContext, useContext } from 'react';
import type { Dispatch, SetStateAction } from 'react';
import type { UploadProps } from 'antd';

import type { PlatformUser } from '../../api';
import type { Project, ProjectAclItem } from '../../types';

/**
 * 项目页的状态契约：类型 + Context + 取用 Hook 放在一起，
 * 上传面板、列表、详情弹窗和三个小弹窗都只认这里。
 */

/** 项目页的状态与动作集合：上传、列表、ACL、转交 */
export interface ProjectsContextValue {
  // 列表
  projects: Project[];
  loading: boolean;
  fetchProjects: () => void;

  // 上传
  projectName: string;
  setProjectName: (value: string) => void;
  uploading: boolean;
  pendingFiles: File[];
  chunkProgress: { received: number; total: number } | null;
  resetUpload: () => void;
  doUpload: () => Promise<void>;
  handleBeforeUpload: UploadProps['beforeUpload'];
  handleDiscardUpload: () => Promise<void>;
  abortChunkedUpload: () => void;

  // 行内改名 / 删除
  editingName: { id: string; name: string } | null;
  setEditingName: Dispatch<SetStateAction<{ id: string; name: string } | null>>;
  handleRename: () => Promise<void>;
  handleDelete: (id: string) => Promise<void>;

  // 详情
  selected: Project | null;
  detailOpen: boolean;
  setDetailOpen: (open: boolean) => void;
  showDetail: (project: Project) => void;
  verifying: boolean;
  repairing: boolean;
  handleVerify: (id: string) => Promise<void>;
  handleRepairBroken: (taskId?: string) => Promise<void>;

  // ACL
  isAdmin: boolean;
  aclItems: ProjectAclItem[] | null;
  aclLoading: boolean;
  aclError: string;
  loadAcl: (id: string) => Promise<void>;
  openAclGrant: (project: Project) => void;
  handleRevokeAcl: (aclId: string) => Promise<void>;

  // 新增授权弹窗
  aclGrantOpen: boolean;
  setAclGrantOpen: (open: boolean) => void;
  aclGrantType: 'user' | 'role';
  setAclGrantType: (type: 'user' | 'role') => void;
  aclGrantGrantee: string;
  setAclGrantGrantee: (value: string) => void;
  aclGrantPerm: string;
  setAclGrantPerm: (perm: string) => void;
  aclGrantStart: string;
  setAclGrantStart: (value: string) => void;
  aclGrantActions: string[];
  setAclGrantActions: (actions: string[]) => void;
  aclGrantExpires: string;
  setAclGrantExpires: (value: string) => void;
  aclGrantUsers: PlatformUser[];
  aclGrantRoles: { name: string; label: string; builtin: boolean }[];
  aclGrantLoading: boolean;
  handleGrantAcl: () => Promise<void>;

  // 转交所有权
  transferOpen: boolean;
  setTransferOpen: (open: boolean) => void;
  transferTarget: string;
  setTransferTarget: (value: string) => void;
  transferUsers: PlatformUser[];
  transferLoading: boolean;
  openTransfer: (project: Project) => void;
  handleTransfer: () => Promise<void>;
}

export const ProjectsContext = createContext<ProjectsContextValue | null>(null);

/** 上传面板、列表、详情、三个弹窗都从这里取状态 */
export function useProjects(): ProjectsContextValue {
  const value = useContext(ProjectsContext);
  if (!value) {
    throw new Error('useProjects 必须在 <ProjectsProvider> 内使用');
  }
  return value;
}
