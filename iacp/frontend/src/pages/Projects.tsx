import { useEffect, useState, useCallback, useRef } from 'react';
import {
  Card,
  Table,
  Button,
  Space,
  Upload,
  Modal,
  Typography,
  Tag,
  Popconfirm,
  App,
  Input,
  Row,
  Col,
  Alert,
  Progress,
  Divider,
  Select,
  Form,
} from 'antd';
import {
  ReloadOutlined,
  DeleteOutlined,
  EyeOutlined,
  FolderAddOutlined,
  FileZipOutlined,
  CloudUploadOutlined,
  CloseOutlined,
  EditOutlined,
  CodeOutlined,
  ExperimentOutlined,
  ToolOutlined,
  SwapOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import type { UploadProps } from 'antd';
import dayjs from 'dayjs';
import { useNavigate } from 'react-router-dom';
import {
  projectApi,
  executionApi,
  uploadApi,
  userApi,
  tokenStore,
  fetchAllPages,
  CHUNKED_UPLOAD_THRESHOLD,
} from '../api';
import type { PlatformUser } from '../api';
import type { Project, FileInfo, ProjectAclItem } from '../types';

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// 产物状态：执行中 / 半成品 / 就绪 / 未全验 / 验证未通过
const STATUS_META: Record<string, { color: string; label: string; tip: string }> = {
  building: {
    color: 'processing',
    label: '生成中',
    tip: '任务正在执行，已完成的节点产物会实时落盘',
  },
  partial: {
    color: 'warning',
    label: '半成品',
    tip: '任务失败或取消，已完成节点的代码已保留，可继续修改或续跑',
  },
  ready: { color: 'success', label: '就绪', tip: '全部节点完成，编译与已发现的测试全部通过' },
  unverified: {
    color: 'gold',
    label: '未全验',
    tip: '节点全部完成且没有编译错误，但验证有缺口（如未做类型/启动检查、测试未运行），结论不完整，详见验证结论',
  },
  broken: {
    color: 'error',
    label: '验证未通过',
    tip: '代码都生成了，但沙箱编译或测试验证失败，见下方错误',
  },
};

function StatusTag({ status, degraded }: { status?: string; degraded?: boolean }) {
  const meta = STATUS_META[status || 'ready'] || STATUS_META.ready;
  // 没做完整验证（缺 tsc / 缺依赖 / 语言暂不支持）时不能显示成"就绪"，
  // 否则又是一次假阳性：项目页说"验证通过"，实际一个字都没编译过。
  if (degraded && (status === 'ready' || status === 'partial')) {
    return (
      <Tag
        color="warning"
        title="未完成完整验证：可能缺少 TypeScript/依赖、测试运行器缺失，或该语言暂不支持编译验证"
        style={{ cursor: 'help' }}
      >
        {meta.label}·未全验
      </Tag>
    );
  }
  return (
    <Tag color={meta.color} title={meta.tip} style={{ cursor: 'help' }}>
      {meta.label}
    </Tag>
  );
}

export default function Projects() {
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
  const navigate = useNavigate();
  const { message } = App.useApp();

  const [editingName, setEditingName] = useState<{ id: string; name: string } | null>(null);
  const [verifying, setVerifying] = useState(false);
  const [repairing, setRepairing] = useState(false);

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
  const [aclGrantExpires, setAclGrantExpires] = useState('');
  const [aclGrantUsers, setAclGrantUsers] = useState<PlatformUser[]>([]);
  const [aclGrantRoles, setAclGrantRoles] = useState<
    { name: string; label: string; builtin: boolean }[]
  >([]);
  const [aclGrantLoading, setAclGrantLoading] = useState(false);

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
      await projectApi.grantAcl(selected.id, {
        grantee_type: aclGrantType,
        grantee_id: grantee,
        perm: aclGrantPerm,
        expires_at: aclGrantExpires ? new Date(aclGrantExpires).toISOString() : null,
      });
      message.success('授权已添加');
      setAclGrantOpen(false);
      await loadAcl(selected.id);
    } catch (e: unknown) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      message.error(detail || '添加授权失败');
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
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      message.error(detail || '撤销授权失败');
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

  const columns: ColumnsType<Project> = [
    {
      title: '项目名称',
      dataIndex: 'name',
      key: 'name',
      ellipsis: true,
      render: (name: string, r: Project) =>
        editingName?.id === r.id ? (
          <Space.Compact style={{ width: '100%' }}>
            <Input
              size="small"
              value={editingName.name}
              onChange={(e) => setEditingName({ ...editingName, name: e.target.value })}
              onPressEnter={handleRename}
              onBlur={handleRename}
              autoFocus
            />
          </Space.Compact>
        ) : (
          <Space size={4}>
            <Typography.Text ellipsis style={{ maxWidth: 200 }}>
              {name}
            </Typography.Text>
            <Button
              type="link"
              size="small"
              icon={<EditOutlined />}
              onClick={(e) => {
                e.stopPropagation();
                setEditingName({ id: r.id, name });
              }}
              style={{ padding: 0 }}
            />
          </Space>
        ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 110,
      align: 'center',
      render: (s: string, r: Project) => (
        <StatusTag status={s} degraded={(r.verify?.degraded?.length || 0) > 0} />
      ),
    },
    {
      title: '文件数',
      dataIndex: 'file_count',
      key: 'file_count',
      width: 80,
      align: 'center',
    },
    {
      title: '大小',
      key: 'total_size',
      width: 100,
      align: 'right',
      render: (_: unknown, r: Project) => formatSize(r.total_size),
    },
    {
      title: '上传时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 170,
      render: (t: string) => dayjs(t).format('YYYY-MM-DD HH:mm:ss'),
    },
    {
      title: '操作',
      key: 'actions',
      width: 180,
      fixed: 'right',
      render: (_: unknown, r: Project) => (
        <Space size={0}>
          <Button
            type="link"
            size="small"
            icon={<CodeOutlined />}
            onClick={() => navigate(`/ide?project=${r.id}`)}
          >
            IDE
          </Button>
          <Button type="link" size="small" icon={<EyeOutlined />} onClick={() => showDetail(r)}>
            详情
          </Button>
          <Popconfirm
            title="确定删除此项目？文件也将一并删除。"
            onConfirm={() => handleDelete(r.id)}
          >
            <Button type="link" size="small" danger icon={<DeleteOutlined />}>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const fileColumns: ColumnsType<FileInfo> = [
    { title: '文件路径', dataIndex: 'path', key: 'path', ellipsis: true },
    {
      title: '来源节点',
      dataIndex: 'node',
      key: 'node',
      width: 90,
      render: (node?: string, r?: FileInfo) => (
        <Space size={4}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {node || r?.owners?.[0] || '-'}
          </Typography.Text>
          {r?.conflict && <Tag color="orange">多节点冲突</Tag>}
        </Space>
      ),
    },
    {
      title: '语法',
      dataIndex: 'valid',
      key: 'valid',
      width: 90,
      render: (valid?: boolean, r?: FileInfo) =>
        valid === false ? (
          <Tag color="red" title={r?.syntax_error}>
            语法错误
          </Tag>
        ) : (
          <Tag color="green">OK</Tag>
        ),
    },
    {
      title: '大小',
      key: 'size',
      width: 100,
      render: (_: unknown, r: FileInfo) => formatSize(r.size),
    },
  ];

  return (
    <>
      <div className="page-art" style={{ backgroundImage: "url('/art/gen/projects.jpg')" }}>
        <div className="page-art-content">
          <div className="page-art-kicker">Project Space · 代码与产物的容器</div>
          <h2 className="page-art-title">项目列表</h2>
          <p className="page-art-sub">上传源码、浏览产物；每一座庭院，都是意图落地之处。</p>
        </div>
      </div>

      <Card title="上传项目" style={{ marginBottom: 16 }}>
        <Space direction="vertical" size="middle" style={{ width: '100%' }}>
          <Input
            size="large"
            placeholder="输入项目名称（可选，留空自动生成）"
            value={projectName}
            onChange={(e) => setProjectName(e.target.value)}
            disabled={uploading}
            allowClear
            prefix={
              projectName ? (
                <Tag color="blue" style={{ marginRight: 4 }}>
                  名称
                </Tag>
              ) : undefined
            }
          />

          <Row gutter={16}>
            <Col xs={24} sm={12}>
              <Card size="small" styles={{ body: { textAlign: 'center', padding: 24 } }}>
                <Upload
                  directory
                  showUploadList={false}
                  beforeUpload={handleBeforeUpload}
                  disabled={uploading}
                >
                  <Button icon={<FolderAddOutlined />} size="large" block disabled={uploading}>
                    选择文件夹
                  </Button>
                </Upload>
                <Typography.Text
                  type="secondary"
                  style={{ display: 'block', marginTop: 8, fontSize: 12 }}
                >
                  选择整个项目文件夹，递归包含所有子目录
                </Typography.Text>
              </Card>
            </Col>
            <Col xs={24} sm={12}>
              <Card size="small" styles={{ body: { textAlign: 'center', padding: 24 } }}>
                <Upload
                  showUploadList={false}
                  beforeUpload={handleBeforeUpload}
                  disabled={uploading}
                  accept=".zip"
                >
                  <Button icon={<FileZipOutlined />} size="large" block disabled={uploading}>
                    上传压缩包
                  </Button>
                </Upload>
                <Typography.Text
                  type="secondary"
                  style={{ display: 'block', marginTop: 8, fontSize: 12 }}
                >
                  选择 .zip 压缩包，自动解压并保留目录结构
                </Typography.Text>
                <Typography.Text
                  type="secondary"
                  style={{ display: 'block', marginTop: 4, fontSize: 12 }}
                >
                  超过 20MB 自动分片上传，中断后重选同一文件可续传
                </Typography.Text>
              </Card>
            </Col>
          </Row>
        </Space>

        {/* 已选择文件摘要 */}
        {pendingFiles.length > 0 && (
          <div
            style={{
              marginTop: 16,
              padding: '12px 16px',
              background: '#eaeedf',
              border: '1px solid #c4cda6',
              borderRadius: 8,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
            }}
          >
            <Space size="middle">
              <Typography.Text strong>
                已选择 <Tag color="green">{pendingFiles.length}</Tag> 个文件
              </Typography.Text>
              <Typography.Text type="secondary">
                总大小 {formatSize(pendingFiles.reduce((s, f) => s + f.size, 0))}
              </Typography.Text>
              {pendingFiles.length <= 5 && (
                <Typography.Text type="secondary" ellipsis style={{ maxWidth: 300 }}>
                  {pendingFiles
                    .map(
                      (f) =>
                        (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name,
                    )
                    .join(', ')}
                </Typography.Text>
              )}
            </Space>
            <Space>
              <Button
                type="primary"
                icon={<CloudUploadOutlined />}
                onClick={doUpload}
                loading={uploading}
                disabled={pendingFiles.length === 0}
              >
                确认上传
              </Button>
              <Button icon={<CloseOutlined />} onClick={resetUpload} disabled={uploading}>
                取消
              </Button>
            </Space>
          </div>
        )}

        {/* 分片上传进度条：大文件通道才有 */}
        {chunkProgress && (
          <div style={{ marginTop: 12 }}>
            <Progress
              percent={Math.round((chunkProgress.received / chunkProgress.total) * 100)}
              size="small"
              status="active"
              format={() => `${chunkProgress.received}/${chunkProgress.total} 片`}
            />
            <Space size="middle">
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                分片上传中，中断后重新选择同一文件可从断点续传
              </Typography.Text>
              <Button size="small" danger onClick={() => abortRef.current?.abort()}>
                取消上传
              </Button>
              <Button size="small" onClick={handleDiscardUpload}>
                放弃并清理
              </Button>
            </Space>
          </div>
        )}
      </Card>

      <Card
        title="项目列表"
        extra={
          <Button icon={<ReloadOutlined />} onClick={fetchProjects} loading={loading}>
            刷新
          </Button>
        }
      >
        <Table
          dataSource={projects}
          columns={columns}
          rowKey="id"
          loading={loading}
          pagination={{ pageSize: 20, showTotal: (total) => `共 ${total} 个项目` }}
        />
      </Card>

      <Modal
        title="项目详情"
        open={detailOpen}
        onCancel={() => setDetailOpen(false)}
        footer={null}
        width={700}
      >
        {selected && (
          <>
            <Typography.Paragraph>
              <Typography.Text strong>ID：</Typography.Text>
              {selected.id}
            </Typography.Paragraph>
            <Typography.Paragraph>
              <Typography.Text strong>描述：</Typography.Text>
              {selected.description || '-'}
            </Typography.Paragraph>
            <Typography.Paragraph>
              <Typography.Text strong>文件总数：</Typography.Text>
              {selected.file_count} 个，总计 {formatSize(selected.total_size)}
            </Typography.Paragraph>

            <Typography.Paragraph>
              <Typography.Text strong>产物状态：</Typography.Text>
              <StatusTag
                status={selected.status}
                degraded={(selected.verify?.degraded?.length || 0) > 0}
              />
              {selected.status_detail?.verify_stale && (
                <Tag color="warning" style={{ marginLeft: 4 }} title="文件改动后未重新验证">
                  结论已过期
                </Tag>
              )}
              {selected.status_detail?.message && (
                <Typography.Text type="secondary" style={{ marginLeft: 8 }}>
                  {selected.status_detail.message}
                </Typography.Text>
              )}
              <Button
                size="small"
                icon={<ExperimentOutlined />}
                loading={verifying}
                style={{ marginLeft: 12 }}
                onClick={() => handleVerify(selected.id)}
              >
                重新验证
              </Button>
              <Button
                size="small"
                icon={<SwapOutlined />}
                style={{ marginLeft: 8 }}
                onClick={() => openTransfer(selected)}
              >
                转交
              </Button>
            </Typography.Paragraph>

            {/* 半成品：说清楚哪些节点没完成、为什么 */}
            {selected.status === 'partial' &&
              (selected.status_detail?.failed_nodes?.length || 0) > 0 && (
                <Alert
                  type="warning"
                  showIcon
                  style={{ marginBottom: 12 }}
                  message="这是半成品项目：任务中断，已完成节点的代码已保留"
                  description={
                    <div style={{ fontSize: 12 }}>
                      {selected.status_detail?.failed_nodes?.map((f) => (
                        <div key={f.node}>
                          节点 {f.node}（{f.description}）失败：{f.error || '未知原因'}
                        </div>
                      ))}
                    </div>
                  }
                />
              )}

            {/* 编译未通过：把沙箱结论和具体错误摆出来，而不是含糊的"已完成" */}
            {selected.status === 'broken' && (
              <Alert
                type="error"
                showIcon
                style={{ marginBottom: 12 }}
                message="验证未通过：文件都在，但编译或测试没过"
                description={
                  <div style={{ fontSize: 12, maxHeight: 180, overflow: 'auto' }}>
                    {(selected.status_detail?.legacy_broken_files?.length || 0) > 0 && (
                      <div style={{ marginBottom: 6, color: '#d46b08' }}>
                        其中 {selected.status_detail!.legacy_broken_files!.length}{' '}
                        个是历史文件（不是本次任务的产物， 自动修复不会处理）：
                        {selected.status_detail!.legacy_broken_files!.join('、')}
                      </div>
                    )}
                    {(selected.verify?.stages || [])
                      .filter((s) => !s.ok)
                      .flatMap((s) =>
                        (s.errors || []).map((e) => (
                          <div key={`${s.name}-${e}`} style={{ whiteSpace: 'pre-wrap' }}>
                            [{s.name}] {e}
                          </div>
                        )),
                      )}
                    {(!selected.verify?.stages || selected.verify.stages.every((s) => s.ok)) &&
                      (selected.verify?.errors || []).map((e) => (
                        <div key={e} style={{ whiteSpace: 'pre-wrap' }}>
                          {e}
                        </div>
                      ))}
                  </div>
                }
              />
            )}

            {/* 编译未通过且坏文件是本任务产出的：给一条"只重跑这些节点"的路 */}
            {selected.status === 'broken' &&
              (selected.status_detail?.broken_nodes?.length || 0) > 0 && (
                <Space style={{ marginBottom: 12 }}>
                  <Button
                    type="primary"
                    danger
                    size="small"
                    icon={<ToolOutlined />}
                    loading={repairing}
                    onClick={() => handleRepairBroken(selected.status_detail?.task_id)}
                  >
                    自动修复（只重跑 {selected.status_detail?.broken_nodes?.length} 个节点）
                  </Button>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    会带着编译错误重新生成：
                    {selected.status_detail?.broken_files?.slice(0, 3).join('、') || '相关文件'}
                  </Typography.Text>
                </Space>
              )}

            {/* 验证强度不足：编译过了，但没做类型检查之类，不能算"验证通过" */}
            {(selected.verify?.degraded?.length || 0) > 0 && (
              <Alert
                type="warning"
                showIcon
                style={{ marginBottom: 12 }}
                message="编译通过，但未完成完整验证"
                description={
                  /* v8 ignore next 2 */
                  (selected.verify?.degraded || []).join('；')
                }
              />
            )}

            <Typography.Text strong>文件列表：</Typography.Text>
            <Table
              dataSource={selected.files}
              columns={fileColumns}
              rowKey="path"
              size="small"
              pagination={false}
              style={{ marginTop: 8 }}
            />

            {/* 资源级 ACL：只读展示，授权/撤销仍按 API 走 */}
            <Divider plain style={{ margin: '16px 0 8px' }}>
              项目访问授权 (ACL)
            </Divider>
            <Space wrap style={{ marginBottom: 8 }}>
              <Button size="small" loading={aclLoading} onClick={() => loadAcl(selected.id)}>
                {aclItems === null ? '加载授权列表' : '刷新授权列表'}
              </Button>
              <Button size="small" onClick={() => openAclGrant(selected)}>
                新增授权
              </Button>
              {aclError && (
                <Typography.Text type="danger" style={{ fontSize: 12 }}>
                  {aclError}
                </Typography.Text>
              )}
            </Space>
            {aclItems !== null &&
              (aclItems.length === 0 ? (
                <Typography.Text type="secondary">
                  暂无额外授权：owner 与管理员始终可访问该项目
                </Typography.Text>
              ) : (
                <Table
                  dataSource={aclItems}
                  rowKey="id"
                  size="small"
                  pagination={false}
                  columns={[
                    {
                      title: '类型',
                      dataIndex: 'grantee_type',
                      key: 'grantee_type',
                      width: 80,
                      render: (v: string) => (
                        <Tag color={v === 'role' ? 'purple' : 'blue'}>
                          {v === 'role' ? '角色' : '用户'}
                        </Tag>
                      ),
                    },
                    { title: '被授权方', dataIndex: 'grantee_id', key: 'grantee_id' },
                    {
                      title: '权限',
                      dataIndex: 'perm',
                      key: 'perm',
                      width: 90,
                      render: (v: string) => (
                        <Tag color={v === 'manage' ? 'red' : v === 'write' ? 'orange' : 'green'}>
                          {v}
                        </Tag>
                      ),
                    },
                    {
                      title: '过期时间',
                      dataIndex: 'expires_at',
                      key: 'expires_at',
                      width: 150,
                      render: (v: string) => (v ? dayjs(v).format('YYYY-MM-DD HH:mm') : '长期有效'),
                    },
                    {
                      title: '操作',
                      key: 'actions',
                      width: 80,
                      render: (_: unknown, row: ProjectAclItem) => (
                        <Popconfirm
                          title={`撤销 ${row.grantee_id} 的 ${row.perm} 授权？`}
                          onConfirm={() => handleRevokeAcl(row.id)}
                          okText="确认"
                          cancelText="取消"
                        >
                          <Button type="link" size="small" danger>
                            撤销
                          </Button>
                        </Popconfirm>
                      ),
                    },
                  ]}
                />
              ))}
          </>
        )}
      </Modal>

      {/* 转交所有权：有排队/执行中的任务时后端 409，需先完成或取消 */}
      <Modal
        title="转交项目"
        open={transferOpen}
        onOk={handleTransfer}
        confirmLoading={transferLoading}
        onCancel={() => setTransferOpen(false)}
        okText="确认转交"
        cancelText="取消"
        okButtonProps={{ danger: true }}
      >
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message="转交后你将失去该项目的管理权"
          description="目标用户需为启用状态；若项目有排队或执行中的任务，需先完成或取消后再转交。"
        />
        <Form layout="vertical">
          <Form.Item label="目标用户" required>
            {transferUsers.length > 0 ? (
              <Select
                showSearch
                optionFilterProp="label"
                placeholder="选择目标用户"
                value={transferTarget || undefined}
                onChange={setTransferTarget}
                options={transferUsers.map((u) => ({
                  value: u.id,
                  label: `${u.nickname || u.username}（${u.username}）`,
                }))}
              />
            ) : (
              <Input
                placeholder="填写目标用户 ID"
                value={transferTarget}
                onChange={(e) => setTransferTarget(e.target.value)}
              />
            )}
          </Form.Item>
          {transferUsers.length === 0 && (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              非管理员无法列出全部用户，请填写对方的用户 ID；管理员会直接看到用户下拉列表。
            </Typography.Text>
          )}
        </Form>
      </Modal>

      {/* 新增授权：owner/管理员可写，后端会校验被授权用户或角色是否存在 */}
      <Modal
        title="新增项目授权"
        open={aclGrantOpen}
        onOk={handleGrantAcl}
        confirmLoading={aclGrantLoading}
        onCancel={() => setAclGrantOpen(false)}
        okText="授权"
        cancelText="取消"
      >
        <Form layout="vertical">
          <Form.Item label="授权对象类型">
            <Select
              value={aclGrantType}
              onChange={(value: 'user' | 'role') => {
                setAclGrantType(value);
                setAclGrantGrantee('');
              }}
              options={[
                { value: 'user', label: '用户' },
                { value: 'role', label: '角色' },
              ]}
            />
          </Form.Item>
          <Form.Item label={aclGrantType === 'user' ? '用户' : '角色'} required>
            {aclGrantType === 'user' && aclGrantUsers.length > 0 ? (
              <Select
                showSearch
                optionFilterProp="label"
                placeholder="选择用户"
                value={aclGrantGrantee || undefined}
                onChange={setAclGrantGrantee}
                options={aclGrantUsers.map((u) => ({
                  value: u.id,
                  label: `${u.nickname || u.username}（${u.username}）`,
                }))}
              />
            ) : aclGrantType === 'role' && aclGrantRoles.length > 0 ? (
              <Select
                showSearch
                optionFilterProp="label"
                placeholder="选择角色"
                value={aclGrantGrantee || undefined}
                onChange={setAclGrantGrantee}
                options={aclGrantRoles.map((r) => ({
                  value: r.name,
                  label: `${r.label || r.name}（${r.name}）`,
                }))}
              />
            ) : (
              <Input
                placeholder={aclGrantType === 'user' ? '目标用户 ID' : '角色标识，如 reviewer'}
                value={aclGrantGrantee}
                onChange={(e) => setAclGrantGrantee(e.target.value)}
              />
            )}
          </Form.Item>
          <Form.Item label="权限">
            <Select
              value={aclGrantPerm}
              onChange={setAclGrantPerm}
              options={[
                { value: 'read', label: 'read · 只读' },
                { value: 'write', label: 'write · 读写' },
                { value: 'manage', label: 'manage · 可管理授权' },
              ]}
            />
          </Form.Item>
          <Form.Item label="过期时间（留空为长期）">
            <Input
              type="datetime-local"
              value={aclGrantExpires}
              onChange={(e) => setAclGrantExpires(e.target.value)}
            />
          </Form.Item>
          {(aclGrantType === 'user' ? aclGrantUsers.length === 0 : aclGrantRoles.length === 0) && (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              非管理员无法列出全部用户/角色，请填写用户 ID 或角色标识；后端会校验其是否存在。
            </Typography.Text>
          )}
        </Form>
      </Modal>
    </>
  );
}
