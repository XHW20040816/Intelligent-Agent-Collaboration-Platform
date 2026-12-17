import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { App } from 'antd';
import type { UploadProps } from 'antd';

import {
  CHUNKED_UPLOAD_THRESHOLD,
  executionApi,
  fetchAllPages,
  projectApi,
  tokenStore,
  uploadApi,
  userApi,
} from '../../api';
import type { PlatformUser } from '../../api';
import type { Project, ProjectAclItem } from '../../types';
import { apiErrorMessage } from '../../utils/apiError';

import { ProjectsContext, type ProjectsContextValue } from './context';

/**
 * 项目页的全部状态与副作用：上传（含大文件分片与断点续传）、列表、行内改名/删除、
 * 详情里的重新验证与「只重跑坏节点」、资源级 ACL 的读写、所有权转交。
 *
 * 组件只负责渲染，交互逻辑集中在这里，便于答辩现场按需求改一处、不影响其它面板。
 */
export function ProjectsProvider({ children }: { children: ReactNode }) {
  const [projects, setProjects] = useState<Project[]>([]);
  const [loading, setLoading] = useState(false);
  const [uploading, setUploading] = useState(false);
  // 分片上传进度：received/total 片；null 表示当前不是分片通道
  const [chunkProgress, setChunkProgress] = useState<{ received: number; total: number } | null>(
    null,
  );
  const [detailOpen, setDetailOpen] = useState(false);
  const [selected, setSelected] = useState<Project | null>(null);
  const [pendingFiles, setPendingFiles] = useState<File[]>([]);
  const [projectName, setProjectName] = useState('');
  const uploadTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  // 分片上传的中止控制器：取消按钮触发 abort，会话保留可续传
  const abortRef = useRef<AbortController | null>(null);
  // 当前分片会话 id 与"放弃清理"标记：取消默认保留断点，放弃才删服务端会话
  const activeSessionRef = useRef('');
  const discardRef = useRef(false);
  const { message } = App.useApp();

  const [editingName, setEditingName] = useState<{ id: string; name: string } | null>(null);
  const [verifying, setVerifying] = useState(false);
  const [repairing, setRepairing] = useState(false);
  const isAdmin = tokenStore.getUser()?.role === 'admin';

  // 项目资源级 ACL（只读）与所有权转交
  const [aclItems, setAclItems] = useState<ProjectAclItem[] | null>(null);
  const [aclLoading, setAclLoading] = useState(false);
  const [aclError, setAclError] = useState('');
  const [transferOpen, setTransferOpen] = useState(false);
  const [transferTarget, setTransferTarget] = useState('');
  const [transferUsers, setTransferUsers] = useState<PlatformUser[]>([]);
  const [transferLoading, setTransferLoading] = useState(false);

  // ACL 写入：授权（用户/角色 + 可选过期时间）与撤销
  const [aclGrantOpen, setAclGrantOpen] = useState(false);
  const [aclGrantType, setAclGrantType] = useState<'user' | 'role'>('user');
  const [aclGrantGrantee, setAclGrantGrantee] = useState('');
  const [aclGrantPerm, setAclGrantPerm] = useState('read');
  const [aclGrantStart, setAclGrantStart] = useState('');
  const [aclGrantActions, setAclGrantActions] = useState<string[]>([]);
  const [aclGrantExpires, setAclGrantExpires] = useState('');
  const [aclGrantUsers, setAclGrantUsers] = useState<PlatformUser[]>([]);
  const [aclGrantRoles, setAclGrantRoles] = useState<
    { name: string; label: string; builtin: boolean }[]
  >([]);
  const [aclGrantLoading, setAclGrantLoading] = useState(false);

  const fetchProjects = useCallback(() => {
    setLoading(true);
    fetchAllPages<Project>((page, size) => projectApi.list(page, size))
      .then(setProjects)
      .catch(() => message.error('加载项目列表失败'))
      .finally(() => setLoading(false));
  }, [message]);

  useEffect(() => {
    fetchProjects();
  }, [fetchProjects]);

  // 修复编译未通过：只重跑产出坏文件的节点，不重跑已跑对的
  const handleRepairBroken = async (taskId?: string) => {
    if (!taskId) {
      message.warning('找不到对应的任务（可能是历史数据），请到任务页手动重跑');
      return;
    }
    setRepairing(true);
    try {
      const res = await executionApi.resume(taskId);
      const n = (res?.resumed_nodes || []).length;
      message.success(`已提交修复：重跑 ${n} 个节点，进度见任务页`);
      setDetailOpen(false);
      fetchProjects();
    } catch (e: unknown) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      message.error(detail || '提交修复失败');
    } finally {
      setRepairing(false);
    }
  };

  // 手动重新验证：用户在编辑器里改完文件后，不必重跑整个任务就能刷新编译结论
  const handleVerify = async (id: string) => {
    setVerifying(true);
    try {
      const updated: Project = await projectApi.verify(id);
      setSelected(updated);
      setProjects((prev) => prev.map((p) => (p.id === updated.id ? updated : p)));
      if (updated.status === 'ready') {
        message.success('重新验证通过：编译无错误');
      } else if (updated.status === 'unverified') {
        message.warning('当前文件编译无错误，但验证有缺口（未做类型/启动检查），结论不完整');
      } else if (updated.status === 'partial') {
        message.warning('当前文件编译通过，但项目仍不完整（有节点没跑完）');
      } else {
        message.error('重新验证未通过，请看下方错误详情');
      }
    } catch (e: unknown) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      message.error(detail || '重新验证失败');
    } finally {
      setVerifying(false);
    }
  };

  const resetUpload = () => {
    setPendingFiles([]);
    setProjectName('');
  };

  const doUpload = async () => {
    // 上传按钮仅在已选文件时渲染，空列表分支在 UI 上不可达
    /* v8 ignore next 2 */
    if (pendingFiles.length === 0) return;
    setUploading(true);
    discardRef.current = false;
    const name = projectName.trim() || undefined;
    try {
      // 超阈值的文件逐个走分片通道（顺序队列，每个文件有独立进度），
      // 单片落盘即确认，中断后重选同一文件可从断点续传
      const bigFiles = pendingFiles.filter((f) => f.size > CHUNKED_UPLOAD_THRESHOLD);
      const smallFiles = pendingFiles.filter((f) => f.size <= CHUNKED_UPLOAD_THRESHOLD);
      let canceled = false;
      for (const file of bigFiles) {
        const controller = new AbortController();
        abortRef.current = controller;
        try {
          const result = await uploadApi.chunkedUpload(file, {
            onProgress: (received, total) => setChunkProgress({ received, total }),
            signal: controller.signal,
            // 会话建立后记下 id：点「放弃并清理」时用它调服务端 abort
            onSession: (sessionId) => {
              activeSessionRef.current = sessionId;
            },
          });
          setChunkProgress(null);
          const prefix = result.resumed ? '续传完成：' : '';
          message.success(
            `${prefix}项目 "${result.session?.filename || file.name}" 分片上传成功并已创建项目`,
          );
        } catch (err) {
          setChunkProgress(null);
          // 用户主动取消：默认保留会话以便续传；「放弃并清理」则连服务端分片一起删
          const aborted =
            (err as { code?: string; name?: string })?.code === 'ERR_CANCELED' ||
            (err as { name?: string })?.name === 'AbortError';
          if (aborted) {
            message.info(
              discardRef.current
                ? '已放弃本次上传并清理服务端分片'
                : '分片上传已取消，重新选择同一文件可从断点续传',
            );
            canceled = true;
            break;
          }
          throw err;
        } finally {
          abortRef.current = null;
        }
      }
      if (!canceled) {
        // 剩余小文件按原有 FormData 通道合并上传（单个文件同样走该通道）
        if (smallFiles.length > 0) {
          const result =
            smallFiles.length === 1
              ? await projectApi.upload(smallFiles[0], name)
              : await projectApi.upload(smallFiles, name);
          message.success(`项目 "${result.name}" (${result.file_count} 个文件) 上传成功`);
        }
        fetchProjects();
        resetUpload();
      }
    } catch {
      message.error('上传失败：大文件中断后重新选择同一文件可从断点续传');
    } finally {
      activeSessionRef.current = '';
      setChunkProgress(null);
      setUploading(false);
    }
  };

  /** 放弃本次分片上传：中断本地请求并删除服务端会话，本地断点记录由 api 层清理 */
  const handleDiscardUpload = async () => {
    const sessionId = activeSessionRef.current;
    discardRef.current = true;
    abortRef.current?.abort();
    if (!sessionId) return;
    try {
      await uploadApi.abort(sessionId);
    } catch {
      // 服务端清理失败不阻塞本地取消：过期会话由后端定期回收
      message.warning('服务端分片清理失败，会话将在过期后自动回收');
    }
  };

  const abortChunkedUpload = () => {
    abortRef.current?.abort();
  };

  const handleBeforeUpload: UploadProps['beforeUpload'] = (_file, fileList) => {
    const files = fileList.map((f) => f as File);
    setPendingFiles(files);

    if (uploadTimer.current) clearTimeout(uploadTimer.current);
    uploadTimer.current = setTimeout(() => {
      // 自动填入文件名作为项目名
      if (files.length === 1) {
        const raw = files[0].name;
        setProjectName((prev) => prev || raw.replace(/\.zip$/i, ''));
      }
    }, 100);

    return false;
  };

  const handleDelete = async (id: string) => {
    try {
      await projectApi.delete(id);
      message.success('项目已删除');
      setProjects((prev) => prev.filter((p) => p.id !== id));
    } catch {
      message.error('删除失败');
    }
  };

  const showDetail = (project: Project) => {
    setSelected(project);
    // 授权列表按需加载，避免每次看详情都多打一次可能 403 的请求
    setAclItems(null);
    setAclError('');
    setDetailOpen(true);
  };

  const loadAcl = async (id: string) => {
    setAclLoading(true);
    setAclError('');
    try {
      const data = await projectApi.acl(id);
      setAclItems(data.items || []);
    } catch (e: unknown) {
      const status = (e as { response?: { status?: number } })?.response?.status;
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      setAclItems(null);
      setAclError(
        status === 403
          ? '仅所有者、管理员或被授予 manage 权限的成员可查看授权'
          : detail || '加载授权列表失败',
      );
    } finally {
      setAclLoading(false);
    }
  };

  const openTransfer = (project: Project) => {
    setSelected(project);
    setTransferTarget('');
    setTransferUsers([]);
    setTransferOpen(true);
    // 只有管理员能列出全部用户；普通所有者改为手填对方用户 ID
    if (tokenStore.getUser()?.role === 'admin') {
      userApi
        .list(1, 100)
        .then((data) => setTransferUsers((data.items || []).filter((u) => u.status === 'active')))
        .catch(() => setTransferUsers([]));
    }
  };

  const openAclGrant = (project: Project) => {
    setSelected(project);
    setAclGrantOpen(true);
    setAclGrantType('user');
    setAclGrantGrantee('');
    setAclGrantPerm('read');
    setAclGrantStart('');
    setAclGrantActions([]);
    setAclGrantExpires('');
    setAclGrantUsers([]);
    setAclGrantRoles([]);
    // 管理员可下拉选择用户/角色；普通所有者手填 ID（后端会校验存在性）
    if (tokenStore.getUser()?.role === 'admin') {
      userApi
        .list(1, 100)
        .then((data) => setAclGrantUsers((data.items || []).filter((u) => u.status === 'active')))
        .catch(() => setAclGrantUsers([]));
      userApi
        .roles()
        .then((data) => setAclGrantRoles(data.items || []))
        .catch(() => setAclGrantRoles([]));
    }
  };

  const handleGrantAcl = async () => {
    if (!selected) return;
    const grantee = aclGrantGrantee.trim();
    if (!grantee) {
      message.warning('请选择或填写被授权方');
      return;
    }
    setAclGrantLoading(true);
    try {
      // 操作白名单与生效窗口都可留空：留空即"该层级下全部操作、立即生效"
      await projectApi.grantAcl(selected.id, {
        grantee_type: aclGrantType,
        grantee_id: grantee,
        perm: aclGrantPerm,
        not_before: aclGrantStart ? new Date(aclGrantStart).toISOString() : null,
        expires_at: aclGrantExpires ? new Date(aclGrantExpires).toISOString() : null,
        actions: aclGrantActions.length ? aclGrantActions : null,
      });
      message.success('授权已添加');
      setAclGrantOpen(false);
      await loadAcl(selected.id);
    } catch (e: unknown) {
      message.error(apiErrorMessage(e, undefined, '添加授权失败'));
    } finally {
      setAclGrantLoading(false);
    }
  };

  const handleRevokeAcl = async (aclId: string) => {
    if (!selected) return;
    try {
      await projectApi.revokeAcl(selected.id, aclId);
      message.success('授权已撤销');
      await loadAcl(selected.id);
    } catch (e: unknown) {
      message.error(apiErrorMessage(e, undefined, '撤销授权失败'));
    }
  };

  const handleTransfer = async () => {
    if (!selected) return;
    const target = transferTarget.trim();
    if (!target) {
      message.warning('请选择或填写目标用户');
      return;
    }
    setTransferLoading(true);
    try {
      await projectApi.transfer(selected.id, target);
      message.success('项目已转交，所有权已移交给目标用户');
      setTransferOpen(false);
      setDetailOpen(false);
      fetchProjects();
    } catch (e: unknown) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      message.error(detail || '转交失败');
    } finally {
      setTransferLoading(false);
    }
  };

  const handleRename = async () => {
    if (!editingName || !editingName.name.trim()) return;
    try {
      await projectApi.rename(editingName.id, editingName.name.trim());
      message.success('项目名称已更新');
      setEditingName(null);
      fetchProjects();
    } catch {
      message.error('重命名失败');
    }
  };

  const value: ProjectsContextValue = {
    projects,
    loading,
    fetchProjects,
    projectName,
    setProjectName,
    uploading,
    pendingFiles,
    chunkProgress,
    resetUpload,
    doUpload,
    handleBeforeUpload,
    handleDiscardUpload,
    abortChunkedUpload,
    editingName,
    setEditingName,
    handleRename,
    handleDelete,
    selected,
    detailOpen,
    setDetailOpen,
    showDetail,
    verifying,
    repairing,
    handleVerify,
    handleRepairBroken,
    isAdmin,
    aclItems,
    aclLoading,
    aclError,
    loadAcl,
    openAclGrant,
    handleRevokeAcl,
    aclGrantOpen,
    setAclGrantOpen,
    aclGrantType,
    setAclGrantType,
    aclGrantGrantee,
    setAclGrantGrantee,
    aclGrantPerm,
    setAclGrantPerm,
    aclGrantStart,
    setAclGrantStart,
    aclGrantActions,
    setAclGrantActions,
    aclGrantExpires,
    setAclGrantExpires,
    aclGrantUsers,
    aclGrantRoles,
    aclGrantLoading,
    handleGrantAcl,
    transferOpen,
    setTransferOpen,
    transferTarget,
    setTransferTarget,
    transferUsers,
    transferLoading,
    openTransfer,
    handleTransfer,
  };

  return <ProjectsContext.Provider value={value}>{children}</ProjectsContext.Provider>;
}
